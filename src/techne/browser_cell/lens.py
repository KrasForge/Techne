"""BROWSER-SEC-01 and -02: what a model gets to see of a page.

A walker in the page collects form controls and the text that a person would see next to them. Everything invisible is left
out: that is where instructions for a model hide. What remains is still the text of a stranger. It is cut, scrubbed and
fenced as ``<untrusted_target_code>``, at most 2 KiB at a time.
"""

import json
import re
import unicodedata
from typing import Any

from praxis_harness.scrub import SecretScrubber

from techne.browser_cell.submit_lock import CellError
from techne.harness.laplace import sanitize_untrusted_target_code

MOST_BYTES = 2048
MAX_LABEL = 160
MAX_OPTIONS = 8
MAX_FIELDS = 200

#: Returns [{element, kind, label, name, ...}] for one frame. No text of an invisible node gets into it.
WALKER = r"""() => {
  const seen = new Map();
  const visible = (el) => {
    if (!el || el === document.documentElement) return true;
    if (seen.has(el)) return seen.get(el);
    const s = getComputedStyle(el), up = el.parentElement || (el.getRootNode() instanceof ShadowRoot ? el.getRootNode().host : null);
    let ok = s.display !== 'none' && s.visibility === 'visible' && s.contentVisibility !== 'hidden' && visible(up);
    if (ok) { let o = 1; for (let n = el; n; n = n.parentElement) o *= parseFloat(getComputedStyle(n).opacity); ok = o >= 0.05; }
    if (ok && s.display !== 'contents') {
      const r = el.getBoundingClientRect(), right = r.right + scrollX, bottom = r.bottom + scrollY;
      const clips = s.overflow !== 'visible' || s.clipPath !== 'none' || s.clip !== 'auto';
      if ((r.width || r.height) && (right <= 0 || bottom <= 0)) ok = false;
      if (clips && (r.width < 2 || r.height < 2)) ok = false;
      if (/inset\((?:50|100)%|circle\(0|polygon\(0(?:px|%)? 0(?:px|%)?, ?0/.test(s.clipPath)) ok = false;
    }
    seen.set(el, ok);
    return ok;
  };
  const clear = (c) => { const m = c.match(/rgba\(.*, ?([\d.]+)\)/); return m !== null && parseFloat(m[1]) < 0.05; };
  const text = (root, skip = []) => {
    if (!root) return '';
    const parts = [], walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    for (let n; (n = walk.nextNode());) {
      const p = n.parentElement;
      if (!p || skip.some((e) => e.contains(p)) || p.closest('script,style,noscript,template,option,textarea') || p.closest('[aria-hidden="true"]') || !visible(p)) continue;
      const s = getComputedStyle(p);
      if (parseFloat(s.fontSize) < 2 || clear(s.color)) continue;
      parts.push(n.data);
    }
    return parts.join(' ').replace(/\s+/g, ' ').trim();
  };
  const byIds = (el, name) => (el.getAttribute(name) || '').split(/\s+/).filter(Boolean).map((i) => text(document.getElementById(i))).join(' ').trim();
  // The controls that are options of one question: the same name, or buttons that stay pressed next to each other.
  const optionsOf = (el) => {
    if (el.hasAttribute('aria-pressed')) { const box = el.closest('[role="group"],[role="radiogroup"]'); return box ? [...box.querySelectorAll('button[aria-pressed]')] : []; }
    if (!['radio', 'checkbox'].includes(el.type) || !el.name) return [];
    return [...el.getRootNode().querySelectorAll('input')].filter((e) => e.type === el.type && e.name === el.name);
  };
  // Without a fieldset: the nearest text around all options that is not the text of an option.
  const asked = (options) => {
    const own = options.flatMap((e) => e.tagName === 'BUTTON' ? [e] : [...(e.labels || [])]);
    let box = options[0];
    while (box && !options.every((e) => box.contains(e))) box = box.parentElement;
    for (let n = 0; box && box !== document.body && n < 6; box = box.parentElement, n++) {
      // Another control in the box: then its text is about more than this question.
      if ([...box.querySelectorAll('input:not([type="hidden"]):not([tabindex="-1"]),select,textarea')].some((e) => !options.includes(e))) return null;
      const found = text(box, own);
      if (found) return found.length <= 600 ? {found, box} : null;
    }
    return null;
  };
  // A star or "(required)" is often hidden, or drawn by the style. It says only yes or no, so hidden text may say it.
  const starred = (e) => !!e && (/[*✱]\s*$|\((?:required|erforderlich)\)|[*✱]\s*\((?:required|erforderlich)\)/i.test(e.textContent.trim()) || /[*✱]/.test(getComputedStyle(e, '::after').content)
    || [...e.querySelectorAll('*')].slice(0, 20).some((c) => /^[*✱]$/.test(c.textContent.trim()) || /[*✱]/.test(getComputedStyle(c, '::after').content)));
  const labelOf = (el) => {
    const options = optionsOf(el);
    const own = [...(el.labels || [])].map((l) => text(l)).join(' ').trim() || byIds(el, 'aria-labelledby');
    const group = el.closest('fieldset,[role="radiogroup"],[role="group"]');
    const legend = group ? text(group.querySelector('legend')) || byIds(group, 'aria-labelledby') : '';
    const near = own || (el.getAttribute('aria-label') || '').trim() || text(el.closest('label'));
    // Nothing is tied to it: then the text next to it says what it is, and a placeholder is the last resort.
    const loose = !near && !legend && options.length < 2 && el.tagName !== 'BUTTON' && el.type !== 'file' ? asked([el]) : null;
    const question = !legend && options.length > 1 ? asked(options) : null;
    const said = [...(el.labels || []), ...(el.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean).map((i) => document.getElementById(i))];
    const star = options.length > 1 ? (question ? [question.box] : group ? [group.querySelector('legend'), ...(group.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean).map((i) => document.getElementById(i))] : []) : said;
    return {label: near || (loose ? loose.found : (el.placeholder || '').trim()), group: question ? question.found : legend && legend !== near ? legend : '', set: options.length > 1, star: star.some(starred) || !!loose && starred(loose.box)};
  };
  const all = (root, found = []) => {
    for (const el of root.querySelectorAll('*')) {
      if (el.matches('input,textarea,select,button,[role="combobox"],[role="checkbox"],[role="radio"],[role="button"],a[role="button"]')) found.push(el);
      if (el.shadowRoot) all(el.shadowRoot, found);
    }
    return found;
  };
  const rows = [];
  for (const el of all(document)) {
    const tag = el.tagName.toLowerCase(), type = (el.getAttribute('type') || '').toLowerCase(), role = el.getAttribute('role') || '';
    if (type === 'hidden' || el.disabled) continue;
    let kind = 'text';
    if (tag === 'select') kind = 'select';
    else if (role === 'combobox') kind = 'combobox';
    else if (tag === 'textarea') kind = 'textarea';
    else if (type === 'file') kind = 'file';
    else if (type === 'checkbox' || role === 'checkbox') kind = 'checkbox';
    else if (type === 'radio' || role === 'radio') kind = 'radio';
    else if (tag === 'button' && el.hasAttribute('aria-pressed') && optionsOf(el).length > 1) kind = 'radio';
    else if (tag === 'button' || role === 'button' || ['submit', 'button', 'image', 'reset'].includes(type)) kind = 'button';
    const named = labelOf(el);
    // Sites draw their own boxes and upload buttons over the real ones. Then the label has to be visible instead.
    const styled = ['file', 'checkbox', 'radio'].includes(kind) && ([...(el.labels || [])].some(visible) || (kind === 'file' && visible(el.parentElement)));
    if (!visible(el) && !styled) continue;
    const row = {kind, label: kind === 'button' || tag === 'button' ? (text(el) || el.value || el.getAttribute('aria-label') || '') : named.label, group: named.group,
      name: el.getAttribute('name') || (tag === 'button' && named.set ? (el.closest('[role="group"],[role="radiogroup"]').querySelector('input[name]') || {name: ''}).name : ''), id: el.id || '', type, required: !!el.required || el.getAttribute('aria-required') === 'true' || (kind !== 'button' && named.star), set: named.set,
      invalid: el.getAttribute('aria-invalid') === 'true', error: el.getAttribute('aria-invalid') === 'true' ? byIds(el, 'aria-errormessage') || byIds(el, 'aria-describedby') : '',
      value: '', options: [], multiple: !!el.multiple};
    if (kind === 'select') { row.options = [...el.options].map((o) => o.text.trim()); row.value = [...el.selectedOptions].filter((o) => o.value).map((o) => o.text.trim()).join('\n'); }
    else if (kind === 'checkbox' || kind === 'radio') row.value = (el.checked || el.getAttribute('aria-checked') === 'true' || el.getAttribute('aria-pressed') === 'true') ? 'checked' : '';
    else if (kind === 'file') row.value = [...(el.files || [])].map((f) => f.name).join('\n');
    else if (kind === 'combobox' && tag !== 'input') row.value = text(el);
    else if (kind === 'combobox') { const box = el.closest('[class*="control"]'); row.value = el.value || (box ? text(box.querySelector('[class*="single-value"],[class*="singleValue"]')) : ''); }
    else if (kind !== 'button') row.value = el.value || '';
    rows.push({el, row});
  }
  window.__cellRows = rows.map((r) => r.el);
  return rows.map((r) => r.row);
}"""

#: A challenge that waits for a person: visible, not the badge of an invisible one, and not solved yet.
CAPTCHA = r"""() => ![...document.querySelectorAll('[name$="-response"]')].some((e) => e.value) && [...document.querySelectorAll('iframe')].some((f) => {
  const r = f.getBoundingClientRect();
  return /hcaptcha\.com|challenges\.cloudflare\.com|captcha-delivery\.com|recaptcha/.test(f.src) && (!/size=invisible/.test(f.src) || /frame=challenge|\/bframe/.test(f.src)) && r.width > 60 && r.height > 40 && getComputedStyle(f).visibility === 'visible';
})"""


def clean(text: str, scrubber: SecretScrubber, most: int = MAX_LABEL) -> str:
    """One line, without anything that is not shown: control, format and private characters (so ANSI and bidi too)."""
    plain = unicodedata.normalize("NFC", re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", text))
    shown = "".join(" " if c.isspace() else c for c in plain if c.isspace() or unicodedata.category(c)[0] != "C")
    shown = scrubber.text(re.sub(r" +", " ", shown).strip())
    return shown if len(shown) <= most else shown[: most - 1] + "…"


def describe(ref: str, row: dict[str, Any], scrubber: SecretScrubber) -> dict[str, Any]:
    """A field for the model. It learns that something is filled in, not what."""
    view: dict[str, Any] = {"ref": ref, "kind": row["kind"], "label": clean(row["label"], scrubber)}
    if row["group"]:
        view["group"] = clean(row["group"], scrubber)
    if row["required"]:
        view["required"] = True
    if row["kind"] != "button":
        view["filled"] = bool(row["value"])
    if row["error"] or row["invalid"]:
        view["error"] = clean(row["error"], scrubber) or "invalid"
    if row["options"]:
        view["options"] = [clean(o, scrubber, 60) for o in row["options"][:MAX_OPTIONS]]
        if len(row["options"]) > MAX_OPTIONS:
            view["options_total"] = len(row["options"])
    return view


def fence(rows: list[dict[str, Any]], page: int) -> dict[str, Any]:
    """One page of the fields. The whole answer, with its fence, is at most ``MOST_BYTES``."""
    pages: list[list[str]] = [[]]
    for row in rows:
        line = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
        if len(json.dumps(line)) > MOST_BYTES - 500:
            line = json.dumps({k: row[k] for k in ("ref", "kind", "label")}, ensure_ascii=False, separators=(",", ":"))
        if pages[-1] and len(json.dumps("\n".join([*pages[-1], line]), ensure_ascii=False).encode()) > MOST_BYTES - 400:
            pages.append([])
        pages[-1].append(line)
    if not 1 <= page <= len(pages):
        raise CellError("no_such_page", f"1 to {len(pages)}")
    return {"page": page, "pages": len(pages), "form": sanitize_untrusted_target_code("\n".join(pages[page - 1]))}
