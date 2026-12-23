"""Playwright DOM inspection and widget interaction helpers for Naukri's chatbot drawer."""

from __future__ import annotations

import time
from typing import Any


DRAWER_SELECTORS = (
    "div.chatbot_Drawer:not(.chatbot_rightHide)",
    "[class*='chatbot_Drawer']:not([class*='rightHide'])",
    "[class*='chatbot-drawer']:not([class*='rightHide'])",
)

CHATBOT_ERROR_MARKERS = (
    "something went wrong",
    "please try again later",
    "try again later",
)

CHATBOT_COMPLETION_MARKERS = (
    "thank you for your responses",
    "thanks for your responses",
    "application submitted",
    "successfully applied",
)


def is_drawer_completion_text(question_text: str) -> bool:
    q_low = (question_text or "").strip().lower()
    return any(tok in q_low for tok in CHATBOT_COMPLETION_MARKERS)

INSPECT_DRAWER_JS = """
(drawer) => {
  const isVisible = (el) => {
    if (!el || el.closest('.d-none')) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };

  let botCandidates = Array.from(
    drawer.querySelectorAll("li.botItem:not(.loader) .botMsg")
  ).filter(isVisible)
   .map(el => (el.innerText || "").trim())
   .filter(t => t.length > 2);

  if (!botCandidates.length) {
    botCandidates = Array.from(
      drawer.querySelectorAll("[class*='botMsg']:not(.loader), [class*='question'], label, p, span")
    ).filter(isVisible)
     .map(el => (el.innerText || "").trim())
     .filter(t => t.length > 3);
  }

  const lastQuestion = botCandidates.length ? botCandidates[botCandidates.length - 1] : "";

  const radios = Array.from(drawer.querySelectorAll("input[type='radio']")).filter(el => !el.disabled);
  if (radios.length) {
    const opts = radios.map(r => {
      const lbl = r.id ? drawer.querySelector(`label[for="${CSS.escape(r.id)}"]`) : null;
      const parentLbl = r.closest("label");
      const textEl = lbl || parentLbl || r.parentElement;
      return (textEl?.innerText || r.value || "").trim();
    });
    return { widgetType: "radio", questionText: lastQuestion, options: opts };
  }

  const checkboxes = Array.from(drawer.querySelectorAll("input[type='checkbox']")).filter(el => !el.disabled);
  if (checkboxes.length) {
    const opts = checkboxes.map(c => {
      const lbl = c.id ? drawer.querySelector(`label[for="${CSS.escape(c.id)}"]`) : null;
      const parentLbl = c.closest("label");
      const textEl = lbl || parentLbl || c.parentElement;
      return (textEl?.innerText || c.value || "").trim();
    });
    return { widgetType: "checkbox", questionText: lastQuestion, options: opts };
  }

  const selects = Array.from(drawer.querySelectorAll("select")).filter(isVisible);
  if (selects.length) {
    const sel = selects[selects.length - 1];
    const opts = Array.from(sel.options).map(o => (o.text || "").trim()).filter(Boolean);
    return { widgetType: "select", questionText: lastQuestion, options: opts };
  }

  const contentEditables = Array.from(
    drawer.querySelectorAll("div.textArea[contenteditable='true'], [contenteditable='true']")
  ).filter(isVisible);
  if (contentEditables.length) {
    return { widgetType: "contenteditable", questionText: lastQuestion, options: [] };
  }

  const textareas = Array.from(drawer.querySelectorAll("textarea")).filter(isVisible);
  if (textareas.length) {
    return { widgetType: "textarea", questionText: lastQuestion, options: [] };
  }

  const textInputs = Array.from(
    drawer.querySelectorAll("input[type='text'], input[type='number'], input:not([type])")
  ).filter(isVisible);
  if (textInputs.length) {
    return { widgetType: "text", questionText: lastQuestion, options: [] };
  }

  const chips = Array.from(
    drawer.querySelectorAll(
      ".singleselect-radiobutton-container [class*='opt'], .singleselect-radiobutton-container button, " +
      "[class*='chip'], [class*='option'], li[role='option'], button[data-value]"
    )
  ).filter(isVisible)
   .map(el => (el.innerText || "").trim())
   .filter(Boolean);
  if (chips.length >= 2) {
    return { widgetType: "chip", questionText: lastQuestion, options: chips };
  }

  return { widgetType: "unknown", questionText: lastQuestion, options: [] };
}
"""


def find_visible_drawer(page: Any) -> Any | None:
    for sel in DRAWER_SELECTORS:
        loc = page.locator(sel).first
        try:
            if loc.count() > 0 and loc.is_visible():
                return loc
        except Exception:
            continue
    return None


def is_application_confirmed(page: Any) -> bool:
    try:
        if "saveapply" in page.url.lower():
            return True
        if find_visible_drawer(page) is not None:
            return False
        if page.get_by_text("Applied to ", exact=False).first.is_visible():
            return True
        if page.get_by_text("successfully applied", exact=False).first.is_visible():
            return True
        if page.get_by_text("Applied", exact=True).first.is_visible():
            return True
    except Exception:
        pass
    return False


def page_has_captcha_or_login(page: Any) -> bool:
    try:
        body_text = page.locator("body").inner_text(timeout=3000).lower()
    except Exception:
        return False
    return any(m in body_text for m in ("verify you are human", "captcha", "enter otp", "login to apply"))


def inspect_drawer_now(page: Any) -> dict[str, Any] | None:
    js = """
    (selectors) => {
      const isVisible = (el) => {
        if (!el || el.closest('.d-none')) return false;
        const style = window.getComputedStyle(el);
        if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
        const rect = el.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0;
      };
      let drawer = null;
      for (const sel of selectors) {
        const cand = document.querySelector(sel);
        if (cand && isVisible(cand)) { drawer = cand; break; }
      }
      if (!drawer) return null;

      const loader = drawer.querySelector("li.botItem.loader, #typing");
      const typingVisible = !!(loader && isVisible(loader));
      const inspectFn = """ + INSPECT_DRAWER_JS.strip() + """;
      const result = inspectFn(drawer);
      result.typingVisible = typingVisible;
      return result;
    }
    """
    try:
        return page.evaluate(js, list(DRAWER_SELECTORS))
    except Exception:
        try:
            page.wait_for_load_state("domcontentloaded", timeout=4000)
        except Exception:
            pass
        return None


def wait_for_drawer_ready(page: Any, timeout_ms: int = 12000) -> dict[str, Any] | None:
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    last_inspected: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        if is_application_confirmed(page):
            return None
        last_inspected = inspect_drawer_now(page)
        if last_inspected is None:
            return None
        q_low = (last_inspected.get("questionText") or "").lower()
        is_greeting_only = "thank you for showing interest" in q_low and "successfully apply" in q_low
        if is_drawer_completion_text(q_low) and last_inspected.get("widgetType", "unknown") == "unknown":
            page.wait_for_timeout(1000)
            continue
        if (
            not last_inspected.get("typingVisible")
            and not is_greeting_only
            and last_inspected.get("widgetType", "unknown") != "unknown"
        ):
            return last_inspected
        page.wait_for_timeout(400)
    return last_inspected


def apply_widget_answer(drawer: Any, inspected: dict[str, Any], answer_idx: int | None, answer_text: str) -> bool:
    wtype = inspected["widgetType"]
    if wtype in {"radio", "checkbox"} and answer_idx is not None:
        inputs = drawer.locator(f"input[type='{wtype}']:not([disabled])")
        target = inputs.nth(answer_idx)
        input_id = target.get_attribute("id")
        if input_id:
            escaped_id = input_id.replace('"', '\\"')
            lbl = drawer.locator(f'label[for="{escaped_id}"]').first
            if lbl.count() > 0 and lbl.is_visible():
                lbl.scroll_into_view_if_needed()
                lbl.click()
                return True
        parent = target.locator("..")
        if parent.count() > 0 and parent.is_visible():
            parent.scroll_into_view_if_needed()
            parent.click()
            return True
        target.evaluate("el => el.click()")
        return True

    if wtype == "select" and answer_idx is not None:
        drawer.locator("select").last.select_option(index=answer_idx)
        return True

    if wtype == "chip" and answer_idx is not None:
        chips = drawer.locator(
            ".singleselect-radiobutton-container [class*='opt'], .singleselect-radiobutton-container button, "
            "[class*='chip'], [class*='option'], li[role='option'], button[data-value]"
        )
        chips.nth(answer_idx).click()
        return True

    if wtype == "contenteditable":
        box = drawer.locator("div.textArea[contenteditable='true'], [contenteditable='true']").last
        box.click()
        box.fill(answer_text)
        return True

    if wtype in {"text", "textarea"}:
        selector = "textarea" if wtype == "textarea" else "input[type='text'], input[type='number'], input:not([type])"
        box = drawer.locator(selector).last
        box.click()
        box.fill(answer_text)
        return True

    return False


def click_drawer_advance(drawer: Any) -> str:
    naukri_send = drawer.locator(".send:not(.disabled) .sendMsg").first
    try:
        if naukri_send.count() > 0 and naukri_send.is_visible():
            label = naukri_send.inner_text().strip() or "Save"
            naukri_send.click()
            return label
    except Exception:
        pass
    for label in ("Next", "Continue", "Save", "Submit"):
        btn = drawer.get_by_role("button", name=label).last
        try:
            if btn.count() > 0 and btn.is_visible() and btn.is_enabled():
                btn.click()
                return label
        except Exception:
            continue
    return ""
