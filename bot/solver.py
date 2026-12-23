"""Two-tier Naukri questionnaire solver: deterministic profile rules + LLM cascade."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any

from bot.llm_client import (
    CloudTransport,
    DEFAULT_CLOUD_MODELS,
    DEFAULT_CLOUD_URL,
    DEFAULT_OLLAMA_MODEL,
    DEFAULT_OLLAMA_URL,
    LLMClient,
    OllamaTransport,
)
from bot.rag import LocalProfileRAG


DEFAULT_MODEL = DEFAULT_OLLAMA_MODEL
DEFAULT_AUTO_SUBMIT = 0.80
DEFAULT_MIN_PLAUSIBLE = 0.45

SENSITIVE_UNKNOWN_KEYWORDS = (
    "variable pay",
    "in-hand",
    "in hand",
    "take home",
    "buyout",
    "bond",
    "agreement",
    "passport",
    "visa",
    "citizenship",
    "background check",
    "criminal",
    "disability",
)

SYSTEM_INSTRUCTIONS = """You answer Naukri job application screening questions on behalf of the candidate using CANDIDATE_PROFILE below.

Rules:
1. Never invent skills, years of experience, degrees, or past employers not in CANDIDATE_PROFILE.
2. Respect constraints strictly: if a question violates a constraint (e.g., 6-day work week, or fixed/total CTC below minimum floor), pick 'No' or set needs_human=true.
3. For open-ended questions where the candidate lacks a specific tool/skill, NEVER start with a blunt 'No'; frame constructively around related strengths and fast ramp-up while staying truthful.
   Example: "Do you have experience with Kubernetes operators?" -> "While I haven't built custom Kubernetes operators yet, I have hands-on experience containerizing Go/FastAPI services with Docker and deploying to Kubernetes, and I can ramp up quickly."
4. If CANDIDATE_PROFILE lacks the information to answer safely, set needs_human=true and confidence <= 0.40.
5. Keep free-text answers concise (1-2 sentences).
6. If a free-text question asks 'How many years...', NEVER answer with just 'Yes' or 'No'; provide a numeric estimate or brief factual explanation."""

CHOICE_SCHEMA = {
    "type": "object",
    "properties": {
        "option_index": {"type": "integer"},
        "confidence": {"type": "number"},
        "needs_human": {"type": "boolean"},
        "reason": {"type": "string"},
    },
    "required": ["option_index", "confidence", "needs_human", "reason"],
}

TEXT_SCHEMA = {
    "type": "object",
    "properties": {
        "answer_text": {"type": "string"},
        "confidence": {"type": "number"},
        "needs_human": {"type": "boolean"},
        "reason": {"type": "string"},
    },
    "required": ["answer_text", "confidence", "needs_human", "reason"],
}


@dataclass(frozen=True)
class QuestionInput:
    """Normalized question payload scraped from the Naukri side pane."""

    question_text: str
    widget_type: str
    options: tuple[str, ...] = ()
    job_context: str = ""

    @property
    def is_choice(self) -> bool:
        return bool(self.options) and self.widget_type in {"radio", "checkbox", "select", "chip"}


@dataclass(frozen=True)
class AnswerResult:
    """Solver output with 3-band confidence routing flags."""

    source: str  # "rule" | "llm"
    option_index: int | None
    answer_text: str
    confidence: float
    needs_human: bool
    flagged_for_review: bool
    reason: str
    model_used: str = ""


def load_profile(path: str | Path) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _match_yes_no_option(want_yes: bool, options: tuple[str, ...]) -> int | None:
    target = "yes" if want_yes else "no"
    for idx, opt in enumerate(options):
        norm = opt.strip().lower()
        if norm == target or norm.startswith(f"{target} ") or norm.startswith(f"{target},"):
            return idx
    return None


def _parse_range_bounds(text: str) -> tuple[float, float] | None:
    low = text.lower()
    if "immediate" in low or "available now" in low:
        return (0.0, 0.0)

    nums = [float(m) for m in re.findall(r"\d+(?:\.\d+)?", low)]
    if not nums:
        return None

    multiplier = 30.0 if "month" in low else (7.0 if "week" in low else 1.0)
    if len(nums) >= 2:
        return (nums[0] * multiplier, nums[1] * multiplier)
    val = nums[0] * multiplier
    if any(tok in low for tok in ("less", "under", "upto", "up to", "<")):
        return (0.0, val)
    if any(tok in low for tok in ("+", "above", "more", ">")):
        return (val, float("inf"))
    return (val, val)


def _pick_numeric_option(value: float, options: tuple[str, ...], allow_nearest: bool = False) -> int | None:
    best_idx: int | None = None
    best_span = float("inf")
    nearest_idx: int | None = None
    nearest_dist = float("inf")

    for idx, opt in enumerate(options):
        bounds = _parse_range_bounds(opt)
        if bounds is None:
            continue
        lo, hi = bounds
        if lo <= value <= hi:
            span = hi - lo
            if span < best_span:
                best_span = span
                best_idx = idx
        elif allow_nearest:
            dist = min(abs(value - lo), abs(value - hi))
            if dist < nearest_dist:
                nearest_dist = dist
                nearest_idx = idx

    return best_idx if best_idx is not None else (nearest_idx if allow_nearest else None)


def _format_number(val: float) -> str:
    return str(int(val)) if float(val).is_integer() else f"{val:g}"


def _choice_or_text(
    question: QuestionInput,
    option_idx: int | None,
    fallback_text: str,
    reason: str,
) -> AnswerResult | None:
    if question.is_choice:
        if option_idx is None:
            return None
        return AnswerResult("rule", option_idx, question.options[option_idx], 1.0, False, False, reason)
    return AnswerResult("rule", None, fallback_text, 1.0, False, False, reason)


def _try_deterministic_rule(question: QuestionInput, profile: dict[str, Any]) -> AnswerResult | None:
    q_low = " ".join(question.question_text.strip().lower().split())

    for pattern, override_ans in profile.get("faq_overrides", {}).items():
        if pattern.strip().lower() in q_low:
            if question.is_choice:
                for idx, opt in enumerate(question.options):
                    if opt.strip().lower() == str(override_ans).strip().lower():
                        return AnswerResult("rule", idx, opt, 1.0, False, False, "Matched faq_overrides")
            else:
                return AnswerResult("rule", None, str(override_ans), 1.0, False, False, "Matched faq_overrides")

    asks_for_link = any(tok in q_low for tok in ("url", "link", "profile", "handle", "share your"))
    if "github" in q_low and (asks_for_link or q_low in {"github", "github?"}) and profile.get("github_url"):
        if not question.is_choice:
            return AnswerResult("rule", None, str(profile["github_url"]), 1.0, False, False, "Matched profile.github_url")
    if "linkedin" in q_low and (asks_for_link or q_low in {"linkedin", "linkedin?"}) and profile.get("linkedin_url"):
        if not question.is_choice:
            return AnswerResult("rule", None, str(profile["linkedin_url"]), 1.0, False, False, "Matched profile.linkedin_url")

    constraints = profile.get("constraints", {})

    if "6 day" in q_low or "6-day" in q_low or "six day" in q_low or "saturdays" in q_low:
        willing = bool(constraints.get("willing_6_day_work_week", False))
        idx = _match_yes_no_option(willing, question.options) if question.is_choice else None
        return _choice_or_text(question, idx, "Yes" if willing else "No", "Matched constraints.willing_6_day_work_week")

    if "5 day" in q_low or "5-day" in q_low or "five day" in q_low:
        willing = bool(constraints.get("willing_5_day_work_week", True))
        idx = _match_yes_no_option(willing, question.options) if question.is_choice else None
        return _choice_or_text(question, idx, "Yes" if willing else "No", "Matched constraints.willing_5_day_work_week")

    if "night shift" in q_low or "rotational shift" in q_low:
        willing = bool(constraints.get("willing_night_shifts", False))
        idx = _match_yes_no_option(willing, question.options) if question.is_choice else None
        return _choice_or_text(question, idx, "Yes" if willing else "No", "Matched constraints.willing_night_shifts")

    if "notice period" in q_low or "how soon can you join" in q_low or "joining time" in q_low:
        days = float(profile.get("notice_period_days", 0))
        label = str(profile.get("notice_period_label") or f"{_format_number(days)} Days")
        idx = _pick_numeric_option(days, question.options, allow_nearest=True) if question.is_choice else None
        text_val = _format_number(days) if "in days" in q_low else label
        return _choice_or_text(question, idx, text_val, "Matched profile.notice_period_days")

    if ("ctc" in q_low or "salary" in q_low or "compensation" in q_low or "fixed" in q_low) and "variable" not in q_low and "in-hand" not in q_low:
        ctc: float | None = None
        reason = ""
        if ("fixed" in q_low or "base" in q_low) and "expected" in q_low and "min_fixed_ctc_lpa" in profile:
            ctc = float(profile["min_fixed_ctc_lpa"])
            reason = "Matched profile.min_fixed_ctc_lpa"
        elif ("fixed" in q_low or "base" in q_low) and "current_fixed_ctc_lpa" in profile and "expected" not in q_low:
            ctc = float(profile["current_fixed_ctc_lpa"])
            reason = "Matched profile.current_fixed_ctc_lpa"
        elif "expected" in q_low or "expectation" in q_low:
            ctc = float(profile["expected_ctc_lpa"])
            reason = "Matched profile.expected_ctc_lpa"
        elif "current" in q_low or "present" in q_low or "last drawn" in q_low or "previous" in q_low:
            ctc = float(profile["current_ctc_lpa"])
            reason = "Matched profile.current_ctc_lpa"
        if ctc is not None:
            idx = _pick_numeric_option(ctc, question.options) if question.is_choice else None
            return _choice_or_text(question, idx, _format_number(ctc), reason)

    if ("currently employed" in q_low or "currently working" in q_low) and profile.get("employment_status_note"):
        note_low = str(profile["employment_status_note"]).lower()
        currently_employed = "not employed" not in note_low and "unemployed" not in note_low
        idx = _match_yes_no_option(currently_employed, question.options) if question.is_choice else None
        return _choice_or_text(
            question,
            idx,
            "Yes" if currently_employed else str(profile["employment_status_note"]),
            "Matched profile.employment_status_note",
        )

    if "relocat" in q_low:
        willing = bool(constraints.get("willing_to_relocate_outside_preferred", False))
        idx = _match_yes_no_option(willing, question.options) if question.is_choice else None
        return _choice_or_text(question, idx, "Yes" if willing else "No", "Matched constraints.willing_to_relocate_outside_preferred")

    if ("current location" in q_low or "current city" in q_low) and profile.get("current_location"):
        loc = str(profile["current_location"])
        if question.is_choice:
            for idx, opt in enumerate(question.options):
                if loc.lower() in opt.lower():
                    return AnswerResult("rule", idx, opt, 1.0, False, False, "Matched profile.current_location")
        else:
            return AnswerResult("rule", None, loc, 1.0, False, False, "Matched profile.current_location")

    if "experience" in q_low or "years" in q_low:
        for skill, yrs in profile.get("skills_years", {}).items():
            if re.search(rf"\b{re.escape(skill.lower())}\b", q_low):
                yrs_f = float(yrs)
                idx = _pick_numeric_option(yrs_f, question.options) if question.is_choice else None
                return _choice_or_text(question, idx, _format_number(yrs_f), f"Matched skills_years.{skill}")
        if "total" in q_low or "overall" in q_low or "relevant" in q_low:
            total_yrs = float(profile["total_experience_years"])
            idx = _pick_numeric_option(total_yrs, question.options) if question.is_choice else None
            return _choice_or_text(question, idx, _format_number(total_yrs), "Matched profile.total_experience_years")

    return None


class QuestionSolver:
    """Solves Naukri questions via rules -> optional RAG -> LLMClient cascade."""

    def __init__(
        self,
        profile: dict[str, Any],
        model: str = DEFAULT_MODEL,
        ollama_url: str = DEFAULT_OLLAMA_URL,
        cloud_api_url: str = DEFAULT_CLOUD_URL,
        cloud_api_key: str = "",
        cloud_models: tuple[str, ...] = DEFAULT_CLOUD_MODELS,
        cloud_timeout_seconds: int = 30,
        cloud_retry_delay: float = 2.0,
        auto_submit_threshold: float = DEFAULT_AUTO_SUBMIT,
        min_plausible_threshold: float = DEFAULT_MIN_PLAUSIBLE,
        rag: LocalProfileRAG | None = None,
        llm_client: LLMClient | None = None,
        transport: OllamaTransport | None = None,
        cloud_transport: CloudTransport | None = None,
    ) -> None:
        self.profile = profile
        self.model = model
        self.auto_submit_threshold = auto_submit_threshold
        self.min_plausible_threshold = min_plausible_threshold
        self.rag = rag
        self.llm = llm_client or LLMClient(
            cloud_api_url=cloud_api_url,
            cloud_api_key=cloud_api_key,
            cloud_models=cloud_models,
            cloud_timeout_seconds=cloud_timeout_seconds,
            cloud_retry_delay=cloud_retry_delay,
            ollama_url=ollama_url,
            ollama_model=model,
            cloud_transport=cloud_transport,
            ollama_transport=transport,
        )
        self._system_message = (
            f"{SYSTEM_INSTRUCTIONS}\n\nCANDIDATE_PROFILE:\n"
            f"{json.dumps(self.profile, indent=2, ensure_ascii=False)}"
        )

    def answer_question(self, question: QuestionInput) -> AnswerResult:
        rule_hit = _try_deterministic_rule(question, self.profile)
        if rule_hit is not None:
            return rule_hit
        return self._ask_llm(question)

    def _build_user_prompt(self, question: QuestionInput) -> tuple[str, dict[str, Any]]:
        parts = [f"QUESTION: {question.question_text}"]
        if question.job_context:
            parts.append(f"JOB_CONTEXT:\n{question.job_context[:700]}")
        if self.rag is not None:
            rag_query = f"{question.question_text}\n{question.job_context[:300]}"
            snippets = self.rag.retrieve(rag_query, top_k=2)
            if snippets:
                parts.append("RELEVANT_RESUME_AND_GITHUB_EXCERPTS:\n- " + "\n- ".join(snippets))

        if question.is_choice:
            indexed = "\n".join(f"{i}: {opt}" for i, opt in enumerate(question.options))
            parts.append(f"OPTIONS:\n{indexed}")
            schema = CHOICE_SCHEMA
        else:
            schema = TEXT_SCHEMA
        return "\n\n".join(parts), schema

    def _ask_llm(self, question: QuestionInput) -> AnswerResult:
        user_msg, schema = self._build_user_prompt(question)
        try:
            resp = self.llm.complete_json(
                system_msg=self._system_message,
                user_msg=user_msg,
                schema=schema,
                schema_name="naukri_answer",
            )
        except json.JSONDecodeError as exc:
            return AnswerResult("llm", None, "", 0.0, True, True, f"Invalid JSON from model: {exc}", self.model)
        return self._apply_guardrails(question, resp.parsed, model_used=resp.model_used)

    def _apply_guardrails(self, question: QuestionInput, parsed: dict[str, Any], model_used: str = "") -> AnswerResult:
        confidence = float(parsed.get("confidence", 0.0))
        model_needs_human = bool(parsed.get("needs_human", False))
        reason = str(parsed.get("reason", ""))
        q_low = question.question_text.lower()

        sensitive_hit = any(kw in q_low for kw in SENSITIVE_UNKNOWN_KEYWORDS)
        needs_human = model_needs_human or sensitive_hit or (confidence < self.min_plausible_threshold)
        flagged_for_review = needs_human or (confidence < self.auto_submit_threshold)

        if sensitive_hit:
            reason = f"Guardrail flagged sensitive/unspecified topic ({reason})"

        if question.is_choice:
            idx = parsed.get("option_index")
            if not isinstance(idx, int) or idx < 0 or idx >= len(question.options):
                return AnswerResult("llm", None, "", 0.0, True, True, f"Out-of-bounds option_index={idx}; {reason}", model_used)
            return AnswerResult("llm", idx, question.options[idx], confidence, needs_human, flagged_for_review, reason, model_used)

        ans_text = str(parsed.get("answer_text", "")).strip()
        if not ans_text:
            needs_human = True
            flagged_for_review = True
            reason = f"Empty answer_text returned; {reason}"
        elif q_low.startswith("how many years") and ans_text.lower().rstrip(".") in {"yes", "no"}:
            needs_human = True
            flagged_for_review = True
            reason = f"Guardrail rejected '{ans_text}' for numeric 'How many years' question; {reason}"
        return AnswerResult("llm", None, ans_text, confidence, needs_human, flagged_for_review, reason, model_used)
