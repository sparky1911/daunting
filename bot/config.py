"""Centralized configuration, paths, logging, and Playwright browser file lock."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
import logging
import os
from pathlib import Path
import sys
from typing import Any, Iterator

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    def load_dotenv(dotenv_path: Path | None = None) -> bool:
        if dotenv_path is None or not Path(dotenv_path).is_file():
            return False
        for line in Path(dotenv_path).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
        return True


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SETTINGS_OVERRIDE_PATH = ROOT / "data" / "settings.json"
load_dotenv(ROOT / ".env")


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes")


def _clamp_int(val: Any, low: int, high: int, default: int) -> int:
    try:
        return max(low, min(high, int(val)))
    except (TypeError, ValueError):
        return default


def _clamp_float(val: Any, low: float, high: float, default: float) -> float:
    try:
        return max(low, min(high, float(val)))
    except (TypeError, ValueError):
        return default


def mask_secret(value: str) -> str:
    """Return a masked display hint for secrets; never reveal plaintext keys."""
    clean = (value or "").strip()
    if not clean:
        return ""
    if len(clean) <= 6:
        return "••••"
    return f"••••{clean[-4:]}"


@dataclass(frozen=True)
class Settings:
    """Runtime settings loaded from environment variables."""

    root: Path = ROOT
    data_dir: Path = ROOT / "data"
    log_dir: Path = ROOT / "logs"
    auth_dir: Path = ROOT / "auth" / "browser-profile"
    artifacts_dir: Path = ROOT / "artifacts"
    db_path: Path = ROOT / "data" / "naukri.db"
    profile_path: Path = ROOT / "data" / "profile.json"
    rag_cache_path: Path = ROOT / "data" / "rag_cache.json"
    browser_lock_path: Path = ROOT / "data" / "browser.lock"
    settings_override_path: Path = DEFAULT_SETTINGS_OVERRIDE_PATH

    # Profile updater
    profile_url: str = os.getenv("NAUKRI_PROFILE_URL", "https://www.naukri.com/mnjuser/profile")
    target_headline: str = os.getenv("TARGET_HEADLINE", "").strip()
    resume_path: Path = Path(os.getenv("RESUME_PATH", str(ROOT / "data" / "shashank_vikram_singh.pdf")))
    updater_dry_run: bool = _env_bool("DRY_RUN", False)
    max_retries: int = int(os.getenv("MAX_RETRIES", "5"))
    retry_base_seconds: int = int(os.getenv("RETRY_BASE_SECONDS", "30"))
    log_retention_days: int = int(os.getenv("LOG_RETENTION_DAYS", "30"))
    job_retention_days: int = int(os.getenv("JOB_RETENTION_DAYS", "3"))

    # Scraper
    scrape_search_url: str = os.getenv(
        "SCRAPE_SEARCH_URL",
        "https://www.naukri.com/golang-python-backend-developer-software-engineer-jobs"
        "?k=golang%2C%20python%2C%20backend%20developer%2C%20software%20engineer"
        "&experience=3&jobAge=1&functionAreaIdGid=3&functionAreaIdGid=5"
        "&glbl_qcrc=1028&glbl_qcrc=1026&glbl_qcrc=1019",
    )
    scrape_max_pages: int = int(os.getenv("SCRAPE_MAX_PAGES", "10"))
    scrape_recommended_enabled: bool = _env_bool("SCRAPE_RECOMMENDED_ENABLED", True)
    scrape_recommended_url: str = os.getenv(
        "SCRAPE_RECOMMENDED_URL",
        "https://www.naukri.com/mnjuser/recommendedjobs?tabClusterId=RecoCID_recommended",
    )
    scrape_recommended_tabs: tuple[str, ...] = tuple(
        t.strip()
        for t in os.getenv(
            "SCRAPE_RECOMMENDED_TABS",
            "Handpicked for you,Applies,Profile,Preferences,You might like",
        ).split(",")
        if t.strip()
    )
    scrape_recommended_max_per_tab: int = int(os.getenv("SCRAPE_RECOMMENDED_MAX_PER_TAB", "100"))
    recommended_max_age_days: int = _clamp_int(os.getenv("RECOMMENDED_MAX_AGE_DAYS", "1"), 0, 30, 1)

    # Applier + Cloud API (primary) + Host Ollama (fallback)
    cloud_api_url: str = os.getenv(
        "CLOUD_API_URL",
        "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    )
    cloud_api_key: str = os.getenv("CLOUD_API_KEY", os.getenv("GEMINI_API_KEY", "")).strip()
    cloud_models: tuple[str, ...] = tuple(
        m.strip()
        for m in os.getenv("CLOUD_MODELS", "gemini-3.5-flash-lite,gemma-4-31b-it").split(",")
        if m.strip()
    )
    cloud_timeout_seconds: int = int(os.getenv("CLOUD_TIMEOUT_SECONDS", "30"))
    ollama_url: str = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434/api/chat")
    ollama_embed_url: str = os.getenv("OLLAMA_EMBED_URL", "http://127.0.0.1:11434/api/embeddings")
    ollama_model: str = os.getenv("OLLAMA_MODEL", "qwen3.5:4b")
    ollama_embed_model: str = os.getenv("OLLAMA_EMBED_MODEL", "nomic-embed-text")
    applier_dry_run: bool = _env_bool("APPLIER_DRY_RUN", False)
    daily_apply_limit: int = _clamp_int(os.getenv("DAILY_APPLY_LIMIT", "50"), 0, 500, 50)
    naukri_heap_size: int = _clamp_int(os.getenv("NAUKRI_HEAP_SIZE", "50"), 0, 500, 50)
    external_heap_size: int = _clamp_int(os.getenv("EXTERNAL_HEAP_SIZE", "250"), 0, 2000, 250)
    max_applications_per_run: int = int(os.getenv("MAX_APPLICATIONS_PER_RUN", "0"))
    max_apply_minutes: int = int(os.getenv("MAX_APPLY_MINUTES", "0"))
    relevance_filter_enabled: bool = _env_bool("RELEVANCE_FILTER_ENABLED", True)
    relevance_batch_size: int = int(os.getenv("RELEVANCE_BATCH_SIZE", "10"))
    filter_strictness: int = _clamp_int(os.getenv("FILTER_STRICTNESS", "2"), 1, 4, 2)
    confidence_auto_submit: float = float(os.getenv("CONFIDENCE_AUTO_SUBMIT", "0.80"))
    confidence_min_plausible: float = float(os.getenv("CONFIDENCE_MIN_PLAUSIBLE", "0.45"))

    # Playwright
    headless: bool = _env_bool("HEADLESS", False)
    action_timeout_ms: int = int(os.getenv("ACTION_TIMEOUT_MS", "15000"))
    navigation_timeout_ms: int = int(os.getenv("NAVIGATION_TIMEOUT_MS", "60000"))


SECRET_FIELDS = ("cloud_api_key", "naukri_user_id", "naukri_password")

SETTING_GROUPS: tuple[tuple[str, str], ...] = (
    ("secrets", "API Keys & Naukri Credentials (masked on load — leave blank to keep current)"),
    ("scraper", "Job Scraper & Retention"),
    ("applier", "Filter, Applier & Models"),
    ("updater", "Profile Updater & Browser"),
)


@dataclass(frozen=True)
class SettingSpec:
    """Single source of truth describing runtime validation and dashboard UI metadata."""

    key: str
    kind: str  # "str" | "bool" | "int" | "float" | "csv" | "select" | "secret" | "secret_text"
    group: str
    label: str
    env_name: str = ""
    bounds: tuple[float, float] | None = None
    step: str | None = None
    full_width: bool = False
    placeholder: str = ""
    options: tuple[tuple[str, str], ...] = ()
    ui_editable: bool = True
    settings_field: bool = True


SETTING_SPECS: tuple[SettingSpec, ...] = (
    # Group 1: Secrets & cloud model cascade
    SettingSpec(
        "cloud_api_key",
        "secret",
        "secrets",
        "GEMINI_API_KEY / CLOUD_API_KEY",
        env_name="GEMINI_API_KEY",
        placeholder="Paste new Gemini API key to rotate...",
    ),
    SettingSpec(
        "naukri_user_id",
        "secret_text",
        "secrets",
        "NAUKRI_USER_ID",
        env_name="NAUKRI_USER_ID",
        placeholder="Enter new Naukri email/ID to override...",
        settings_field=False,
    ),
    SettingSpec(
        "naukri_password",
        "secret",
        "secrets",
        "NAUKRI_PASSWORD",
        env_name="NAUKRI_PASSWORD",
        placeholder="Enter new password to override...",
        settings_field=False,
    ),
    SettingSpec("cloud_models", "csv", "secrets", "CLOUD_MODELS (comma-separated cascade)"),
    # Group 2: Scraper & retention
    SettingSpec("scrape_search_url", "str", "scraper", "SCRAPE_SEARCH_URL", full_width=True),
    SettingSpec("scrape_max_pages", "int", "scraper", "SCRAPE_MAX_PAGES", bounds=(1, 50)),
    SettingSpec("job_retention_days", "int", "scraper", "JOB_RETENTION_DAYS (auto-flush older jobs, 0=off)", bounds=(0, 90)),
    SettingSpec("scrape_recommended_tabs", "csv", "scraper", "SCRAPE_RECOMMENDED_TABS (comma-separated)"),
    SettingSpec("scrape_recommended_max_per_tab", "int", "scraper", "SCRAPE_RECOMMENDED_MAX_PER_TAB", bounds=(10, 500)),
    SettingSpec("recommended_max_age_days", "int", "scraper", "RECOMMENDED_MAX_AGE_DAYS (1=today/yesterday, 0=off)", bounds=(0, 30)),
    SettingSpec("scrape_recommended_url", "str", "scraper", "SCRAPE_RECOMMENDED_URL", full_width=True),
    SettingSpec("scrape_recommended_enabled", "bool", "scraper", "SCRAPE_RECOMMENDED_ENABLED"),
    # Group 3: Filter, applier & models
    SettingSpec(
        "filter_strictness",
        "select",
        "applier",
        "FILTER_STRICTNESS (1=Lenient .. 4=Laser Strict)",
        bounds=(1, 4),
        options=(
            ("1", "1 - Lenient"),
            ("2", "2 - Balanced (Default)"),
            ("3", "3 - Focused"),
            ("4", "4 - Laser Strict"),
        ),
    ),
    SettingSpec("relevance_batch_size", "int", "applier", "RELEVANCE_BATCH_SIZE", bounds=(1, 30)),
    SettingSpec("confidence_auto_submit", "float", "applier", "CONFIDENCE_AUTO_SUBMIT (0.50–0.99)", bounds=(0.50, 0.99), step="0.01"),
    SettingSpec("confidence_min_plausible", "float", "applier", "CONFIDENCE_MIN_PLAUSIBLE (0.10–0.80)", bounds=(0.10, 0.80), step="0.01"),
    SettingSpec("daily_apply_limit", "int", "applier", "DAILY_APPLY_LIMIT (Naukri cap/day, 0=unlimited)", bounds=(0, 500)),
    SettingSpec("naukri_heap_size", "int", "applier", "NAUKRI_HEAP_SIZE (max queued Easy Apply jobs)", bounds=(0, 500)),
    SettingSpec("external_heap_size", "int", "applier", "EXTERNAL_HEAP_SIZE (max ranked External Site jobs)", bounds=(0, 2000)),
    SettingSpec("max_applications_per_run", "int", "applier", "MAX_APPLICATIONS_PER_RUN (0=all within quota)", bounds=(0, 500)),
    SettingSpec("max_apply_minutes", "int", "applier", "MAX_APPLY_MINUTES (0=unlimited)", bounds=(0, 600)),
    SettingSpec("cloud_timeout_seconds", "int", "applier", "CLOUD_TIMEOUT_SECONDS", bounds=(5, 300)),
    SettingSpec("ollama_model", "str", "applier", "OLLAMA_MODEL"),
    SettingSpec("ollama_embed_model", "str", "applier", "OLLAMA_EMBED_MODEL"),
    SettingSpec("ollama_url", "str", "applier", "OLLAMA_URL"),
    SettingSpec("ollama_embed_url", "str", "applier", "OLLAMA_EMBED_URL"),
    SettingSpec("cloud_api_url", "str", "applier", "CLOUD_API_URL"),
    SettingSpec("relevance_filter_enabled", "bool", "applier", "RELEVANCE_FILTER_ENABLED"),
    SettingSpec("applier_dry_run", "bool", "applier", "APPLIER_DRY_RUN (no final submit)"),
    # Group 4: Profile updater & browser
    SettingSpec("target_headline", "str", "updater", "TARGET_HEADLINE", placeholder="Leave blank to toggle trailing dot cleanly"),
    SettingSpec("max_retries", "int", "updater", "MAX_RETRIES", bounds=(1, 10)),
    SettingSpec("updater_dry_run", "bool", "updater", "DRY_RUN (updater)"),
    SettingSpec("headless", "bool", "updater", "HEADLESS browser"),
    # Env-backed internal settings not shown in UI panel
    SettingSpec("profile_url", "str", "internal", "NAUKRI_PROFILE_URL", ui_editable=False),
    SettingSpec("retry_base_seconds", "int", "internal", "RETRY_BASE_SECONDS", bounds=(5, 300), ui_editable=False),
    SettingSpec("log_retention_days", "int", "internal", "LOG_RETENTION_DAYS", bounds=(1, 365), ui_editable=False),
)

_SPEC_BY_KEY: dict[str, SettingSpec] = {spec.key: spec for spec in SETTING_SPECS}


def _read_overrides_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _split_csv(val: Any) -> tuple[str, ...]:
    if isinstance(val, (list, tuple)):
        return tuple(str(x).strip() for x in val if str(x).strip())
    return tuple(x.strip() for x in str(val or "").split(",") if x.strip())


def _coerce_override_value(spec: SettingSpec, raw: Any, default: Any) -> Any:
    if spec.kind == "bool":
        return raw if isinstance(raw, bool) else str(raw).strip().lower() in ("1", "true", "yes")
    if spec.kind in ("int", "select"):
        low, high = spec.bounds or (0, 10_000)
        return _clamp_int(raw, int(low), int(high), int(default))
    if spec.kind == "float":
        low, high = spec.bounds or (0.0, 1.0)
        return _clamp_float(raw, float(low), float(high), float(default))
    if spec.kind == "csv":
        return _split_csv(raw) or None
    if spec.kind in ("secret", "secret_text"):
        return str(raw or "").strip()
    return str(raw).strip() if raw is not None else None


def get_settings_schema() -> list[dict[str, Any]]:
    """Return grouped UI field metadata derived directly from SETTING_SPECS."""
    groups: list[dict[str, Any]] = []
    for group_id, title in SETTING_GROUPS:
        fields = []
        for spec in SETTING_SPECS:
            if not spec.ui_editable or spec.group != group_id:
                continue
            item: dict[str, Any] = {
                "key": spec.key,
                "kind": spec.kind,
                "label": spec.label,
                "full_width": spec.full_width,
            }
            if spec.bounds is not None:
                item["min"] = spec.bounds[0]
                item["max"] = spec.bounds[1]
            if spec.step is not None:
                item["step"] = spec.step
            if spec.placeholder:
                item["placeholder"] = spec.placeholder
            if spec.options:
                item["options"] = [{"value": v, "label": lbl} for v, lbl in spec.options]
            fields.append(item)
        groups.append({"id": group_id, "title": title, "fields": fields})
    return groups


def load_settings(settings_override_path: Path | None = None) -> Settings:
    """Build fresh Settings from .env/process env overlaid with persistent data/settings.json."""
    load_dotenv(ROOT / ".env")
    override_file = settings_override_path or DEFAULT_SETTINGS_OVERRIDE_PATH
    ov = _read_overrides_file(override_file)

    # Sync credential/API-key overrides to process env so updater/auth see latest UI edits cleanly.
    for spec in SETTING_SPECS:
        if spec.env_name and spec.key in ov:
            val = str(ov.get(spec.key) or "").strip()
            if val:
                os.environ[spec.env_name] = val
            else:
                os.environ.pop(spec.env_name, None)

    base = Settings(settings_override_path=override_file)
    kwargs: dict[str, Any] = {}
    for spec in SETTING_SPECS:
        if not spec.settings_field or spec.key not in ov:
            continue
        coerced = _coerce_override_value(spec, ov[spec.key], getattr(base, spec.key))
        if coerced is not None:
            kwargs[spec.key] = coerced

    return Settings(
        settings_override_path=override_file,
        **{k: v for k, v in kwargs.items() if hasattr(base, k)},
    )


def get_settings_view(settings_override_path: Path | None = None) -> dict[str, Any]:
    """Return UI-safe configuration snapshot with secrets masked."""
    s = load_settings(settings_override_path)
    ov = _read_overrides_file(s.settings_override_path)
    view: dict[str, Any] = {}

    for spec in SETTING_SPECS:
        if not spec.ui_editable:
            continue
        if spec.kind in ("secret", "secret_text"):
            if spec.settings_field:
                raw_val = str(getattr(s, spec.key, "") or "")
            else:
                raw_val = str(
                    ov.get(spec.key) if spec.key in ov else os.getenv(spec.env_name, "")
                ).strip()
            view[f"{spec.key}_configured"] = bool(raw_val)
            view[f"{spec.key}_masked"] = mask_secret(raw_val)
        else:
            val = getattr(s, spec.key)
            view[spec.key] = ", ".join(val) if spec.kind == "csv" else val

    return view


def save_settings_overrides(updates: dict[str, Any], settings_override_path: Path | None = None) -> dict[str, Any]:
    """Validate and atomically persist UI-edited settings to data/settings.json (0600)."""
    target = settings_override_path or DEFAULT_SETTINGS_OVERRIDE_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    current = _read_overrides_file(target)

    for key, val in updates.items():
        spec = _SPEC_BY_KEY.get(key)
        if spec is not None and spec.ui_editable:
            if spec.kind in ("secret", "secret_text"):
                # Blank secret input preserves existing key unless explicit clear_<field>=True is sent.
                if updates.get(f"clear_{key}"):
                    current[key] = ""
                elif val is not None and str(val).strip():
                    current[key] = str(val).strip()
            else:
                current[key] = val
        elif key.startswith("clear_") and updates.get(key):
            secret_name = key[len("clear_") :]
            if secret_name in SECRET_FIELDS:
                current[secret_name] = ""

    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(current, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(target)
    return get_settings_view(target)


def ensure_directories(settings: Settings) -> None:
    """Create persistent directories if they do not exist."""
    for folder in (
        settings.data_dir,
        settings.log_dir,
        settings.auth_dir.parent,
        settings.artifacts_dir,
    ):
        folder.mkdir(parents=True, exist_ok=True)


def setup_logger(settings: Settings, name: str = "naukri-bot") -> logging.Logger:
    """Configure shared file and stdout logger."""
    ensure_directories(settings)
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    fh = logging.FileHandler(settings.log_dir / "automation.log")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(sh)
    return logger


@contextmanager
def browser_session_lock(settings: Settings) -> Iterator[None]:
    """Serialize Playwright access to the shared persistent browser profile."""
    ensure_directories(settings)
    lock_file = settings.browser_lock_path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        finally:
            lock_file.close()
