"""EspoCRM UI driver.

Every public action follows the same contract:

1. Check that the screen is the one the action needs. If it isn't, say what is
   on screen instead of guessing.
2. Point at the element it is about to use (animated cursor and highlight).
3. Use the element with real clicks and keystrokes.
4. Read the screen back and return what is actually there.

The agent may only report success that came back from step 4.
"""

from __future__ import annotations

import asyncio
import inspect
import re
import time
import unicodedata
from typing import Any, Awaitable, Callable

from playwright.async_api import Locator, Page
from playwright.async_api import TimeoutError as PWTimeout

from .overlay import Overlay

# Called before each field and between keystrokes. May be async: the voice session uses that to
# pause typing while the user is talking, then answer once it knows whether they really interrupted.
AbortCheck = Callable[[], "bool | Awaitable[bool]"]


async def _aborted(check: AbortCheck) -> bool:
    r = check()
    return bool(await r) if inspect.isawaitable(r) else bool(r)

FORM_PAGES = ("contact_create_form", "contact_edit_form")

# (selector inside #main, label shown next to the highlight)
TEXT_FIELDS: dict[str, tuple[str, str]] = {
    "first_name": ('input[data-name="firstName"]', "First Name"),
    "last_name": ('input[data-name="lastName"]', "Last Name"),
    "email": ('.field[data-name="emailAddress"] input.email-address', "Email"),
    "phone": ('.field[data-name="phoneNumber"] input.phone-number', "Phone"),
    "address_street": ('textarea[data-name="addressStreet"]', "Street"),
    "address_city": ('input[data-name="addressCity"]', "City"),
    "address_state": ('input[data-name="addressState"]', "State"),
    "address_postal_code": ('input[data-name="addressPostalCode"]', "Postal Code"),
    "address_country": ('input[data-name="addressCountry"]', "Country"),
    "description": ('textarea[data-name="description"]', "Description"),
}
# Fill order matches the on-screen layout: salutation, names, account, then the rest.
FIELD_ORDER = ["salutation", "first_name", "last_name", "account", *list(TEXT_FIELDS)[2:]]

SALUTATION_ALIASES = {"mister": "Mr.", "doctor": "Dr.", "miss": "Ms.", "missus": "Mrs.", "misses": "Mrs."}

POINT_TARGETS: dict[str, tuple[str, str]] = {
    "contacts_menu": ('#navbar a.nav-link[href="#Contact"]', "Contacts"),
    "create_contact_button": ('#main .header-buttons a[data-action="create"]', "Create Contact"),
    "save_button": ('#main .detail-button-container button[data-action="save"]', "Save"),
    "cancel_button": (
        '#main .detail-button-container button[data-action="cancel"], '
        '#main .detail-button-container button[data-action="cancelEdit"]',
        "Cancel",
    ),
    "edit_button": ('#main .detail-button-container button[data-action="edit"]', "Edit"),
    "search_box": ('#main input[data-name="textFilter"]', "Search"),
    "name_fields": ('#main .field[data-name="name"]', "Name"),
    "account_field": ('#main .field[data-name="accounts"]', "Accounts"),
    "email_field": ('#main .field[data-name="emailAddress"]', "Email"),
    "phone_field": ('#main .field[data-name="phoneNumber"]', "Phone"),
    "address_field": ('#main .field[data-name="address"]', "Address"),
    "description_field": ('#main .field[data-name="description"]', "Description"),
    "assigned_user_field": ('#main .field[data-name="assignedUser"]', "Assigned User"),
    "teams_field": ('#main .field[data-name="teams"]', "Teams"),
}

# Reads the current screen into a compact, model-friendly summary.
SCREEN_JS = r"""
() => {
  const vis = (el) => {
    if (!el) return false;
    if (!el.getClientRects().length) return false;
    const cs = getComputedStyle(el);
    return cs.visibility !== 'hidden' && cs.display !== 'none';
  };
  const txt = (el) => (el ? el.innerText.replace(/\s+/g, ' ').trim() : '');
  const main = document.querySelector('#main') || document.body;
  const hash = location.hash || '#';
  const out = { url_hash: hash };
  const login = document.querySelector('#btn-login');
  if (login && vis(login)) { out.page = 'login'; return out; }

  out.title = txt(main.querySelector('.page-header .header-title'));
  const editSave = [...main.querySelectorAll('.detail-button-container button[data-action="save"]')].find(vis);
  let m;
  if (/^#Contact\/create/.test(hash)) out.page = 'contact_create_form';
  else if ((m = hash.match(/^#Contact\/(view|edit)\/([A-Za-z0-9]+)/))) {
    out.record_id = m[2];
    out.page = editSave ? 'contact_edit_form' : 'contact_detail';
  } else if (/^#Contact(\/list.*)?$/.test(hash)) out.page = 'contact_list';
  else if (hash === '#' || hash === '') out.page = 'home';
  else out.page = 'other';

  const val = (sel) => { const e = main.querySelector(sel); return e ? e.value : null; };
  if (out.page === 'contact_create_form' || out.page === 'contact_edit_form') {
    out.form = {
      salutation: val('select[data-name="salutationName"]'),
      first_name: val('input[data-name="firstName"]'),
      last_name: val('input[data-name="lastName"]'),
      account: [...main.querySelectorAll('.field[data-name="accounts"] .link-item-name')].map(txt).join(', '),
      email: val('.field[data-name="emailAddress"] input.email-address'),
      phone: val('.field[data-name="phoneNumber"] input.phone-number'),
      address_street: val('textarea[data-name="addressStreet"]'),
      address_city: val('input[data-name="addressCity"]'),
      address_state: val('input[data-name="addressState"]'),
      address_postal_code: val('input[data-name="addressPostalCode"]'),
      address_country: val('input[data-name="addressCountry"]'),
      description: val('textarea[data-name="description"]'),
    };
  }
  if (out.page === 'contact_detail') {
    const f = (n) => { const t = txt(main.querySelector(`.record .field[data-name="${n}"]`)); return t === 'None' ? '' : t; };
    out.record = {
      name: f('name'), account: f('accounts'), email: f('emailAddress'), phone: f('phoneNumber'),
      address: f('address'), description: f('description'), assigned_user: f('assignedUser'),
    };
  }
  if (out.page === 'contact_list') {
    out.search_text = val('input[data-name="textFilter"]') || '';
    out.rows = [...main.querySelectorAll('.list-row')].slice(0, 8).map(r => ({
      id: r.dataset.id,
      name: txt(r.querySelector('td[data-name="name"]')),
      email: txt(r.querySelector('td[data-name="emailAddress"]')),
    }));
  }
  const errFields = [...main.querySelectorAll('.has-error')].filter(vis)
    .map(c => txt(c.querySelector('label')).replace(/\s*\*$/, '')).filter(Boolean);
  const errMsgs = [...document.querySelectorAll('.popover')].filter(vis)
    .map(p => txt(p.querySelector('.popover-content') || p)).filter(Boolean);
  if (errFields.length || errMsgs.length) out.validation_errors = { fields: errFields, messages: errMsgs };
  const note = document.querySelector('#notification');
  if (note && vis(note) && txt(note)) out.notification = txt(note);
  const modal = [...document.querySelectorAll('.modal.in')].filter(md => vis(md.querySelector('.modal-dialog'))).pop();
  if (modal) {
    out.dialog = {
      text: txt(modal.querySelector('.modal-body')).slice(0, 400),
      buttons: [...modal.querySelectorAll('.modal-footer button')].filter(vis).map(txt),
    };
    if (/might already exist/i.test(out.dialog.text)) {
      out.dialog.kind = 'duplicate_warning';
      out.dialog.matches = [...modal.querySelectorAll('.list-row')].slice(0, 5).map(r => ({
        name: txt(r.querySelector('[data-name="name"]')),
        account: txt(r.querySelector('[data-name="account"]')),
        email: txt(r.querySelector('[data-name="emailAddress"]')),
      }));
    }
  }
  return out;
}
"""


def _norm(s: str | None) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("\xa0", " ")).strip().lower()


def _digits(s: str | None) -> str:
    return re.sub(r"\D", "", s or "")


class Espo:
    def __init__(self, page: Page, ui: Overlay, base_url: str, type_delay_ms: int = 35):
        self.page = page
        self.ui = ui
        self.base_url = base_url.rstrip("/") + "/"
        self.type_delay = type_delay_ms
        self.last_saved_id: str | None = None

    # ------------------------------------------------------------------ basics

    async def login(self) -> None:
        if not self.page.url.startswith(self.base_url):
            await self.page.goto(self.base_url, wait_until="domcontentloaded")
        await self.ensure_logged_in()

    async def ensure_logged_in(self) -> None:
        btn = self.page.locator("#btn-login")
        try:
            await btn.wait_for(state="visible", timeout=1500)
        except PWTimeout:
            pass
        if await btn.is_visible():
            await btn.click()
        await self.page.locator('#navbar a.nav-link[href="#Contact"]').first.wait_for(state="attached", timeout=30000)

    async def screen(self) -> dict[str, Any]:
        return await self.page.evaluate(SCREEN_JS)

    def _main(self, selector: str) -> Locator:
        return self.page.locator(f"#main {selector}").filter(visible=True).first

    async def _point(self, loc: Locator, label: str, *, hold: bool = False) -> None:
        await loc.scroll_into_view_if_needed(timeout=5000)
        box = await loc.bounding_box()
        if box:
            await self.ui.point(box, label, hold=hold)

    async def _click(self, loc: Locator, label: str) -> None:
        await self._point(loc, label)
        await self.ui.pass_through(True)
        try:
            await loc.click(timeout=6000)
        finally:
            await self.ui.pass_through(False)
        await self.ui.click_fx()

    async def _wait_for(self, predicate: Callable[[dict], bool], timeout: float = 10.0) -> dict:
        """Poll the screen until predicate(screen) is true; return the last screen either way."""
        deadline = time.monotonic() + timeout
        s = await self.screen()
        while not predicate(s) and time.monotonic() < deadline:
            await asyncio.sleep(0.15)
            s = await self.screen()
        return s

    @staticmethod
    def _summary(s: dict) -> dict:
        """Trim a screen dict to what the model needs."""
        keep = ("page", "title", "record_id", "form", "record", "rows", "search_text",
                "validation_errors", "notification", "dialog")
        return {k: s[k] for k in keep if s.get(k) not in (None, "", [], {})}

    # ----------------------------------------------------------------- actions

    async def get_screen(self) -> dict:
        await self.ensure_logged_in()
        return {"ok": True, "screen": self._summary(await self.screen())}

    async def open_contacts_list(self) -> dict:
        await self.ensure_logged_in()
        s = await self.screen()
        if s["page"] == "contact_list":
            return {"ok": True, "note": "The Contacts list was already open.", "screen": self._summary(s)}
        link = self.page.locator('#navbar a.nav-link[href="#Contact"]').filter(visible=True).first
        if await link.count():
            await self._click(link, "Contacts")
        else:  # collapsed sidebar on a narrow window: fall back to the route
            await self.page.evaluate("location.hash = '#Contact'")
        s = await self._wait_for(lambda s: s["page"] == "contact_list" or "dialog" in s, 8)
        if s.get("dialog"):
            return await self._unsaved_changes_blocked(s)
        ok = s["page"] == "contact_list"
        return {"ok": ok, "screen": self._summary(s), **({} if ok else {"error": "Contacts list did not open."})}

    async def _unsaved_changes_blocked(self, s: dict) -> dict:
        # EspoCRM asks before leaving a form with unsaved input. Stay on the form.
        dialog = s["dialog"]
        cancel = self.page.locator(".modal.in .modal-footer button").filter(has_text=re.compile("cancel|no|stay", re.I))
        if await cancel.count():
            await cancel.first.click()
        return {
            "ok": False,
            "error": "The open form has unsaved changes, so EspoCRM asked before leaving. "
                     "I stayed on the form. Ask the user whether to discard it (cancel_form) or save it first.",
            "dialog_text": dialog.get("text"),
            "screen": self._summary(await self.screen()),
        }

    async def open_new_contact_form(self) -> dict:
        await self.ensure_logged_in()
        s = await self.screen()
        if s["page"] == "contact_create_form":
            return {"ok": True, "note": "A new-contact form was already open; nothing was changed.",
                    "screen": self._summary(s)}
        if s["page"] == "contact_edit_form":
            return {"ok": False, "error": "An existing contact is being edited. Save or cancel that first.",
                    "screen": self._summary(s)}
        if s["page"] != "contact_list":
            r = await self.open_contacts_list()
            if not r["ok"]:
                return r
            await asyncio.sleep(0.5)
        btn = self._main('.header-buttons a[data-action="create"]')
        await btn.wait_for(state="visible", timeout=8000)
        await self._click(btn, "Create Contact")
        s = await self._wait_for(lambda s: s["page"] == "contact_create_form" and s.get("form") is not None, 10)
        await self._main(TEXT_FIELDS["last_name"][0]).wait_for(state="visible", timeout=8000)
        s = await self.screen()
        ok = s["page"] == "contact_create_form"
        return {"ok": ok, "screen": self._summary(s), **({} if ok else {"error": "The create form did not open."})}

    async def fill_contact_form(self, fields: dict[str, Any], should_abort: AbortCheck = lambda: False) -> dict:
        await self.ensure_logged_in()
        s = await self.screen()
        if s.get("dialog", {}).get("kind") == "duplicate_warning":
            await self._close_dialog()
            s = await self.screen()
        if s["page"] not in FORM_PAGES:
            return {"ok": False, "error": f"No contact form is open (screen: {s['page']}). "
                                          "Open one with open_new_contact_form or edit_contact first.",
                    "screen": self._summary(s)}

        # NFC: "ü" as one character, however the model encoded it. Accents are never stripped.
        wanted = {k: unicodedata.normalize("NFC", "" if v is None else str(v).strip())
                  for k, v in fields.items() if k in FIELD_ORDER}
        unknown = [k for k in fields if k not in FIELD_ORDER]
        applied: dict[str, str] = {}
        failed: dict[str, Any] = {}
        skipped: list[str] = []

        for key in FIELD_ORDER:
            if key not in wanted:
                continue
            if await _aborted(should_abort):
                skipped.append(key)
                continue
            value = wanted[key]
            try:
                if key == "salutation":
                    res = await self._set_salutation(value)
                elif key == "account":
                    res = await self._set_account(value)
                else:
                    res = await self._set_text(key, value, should_abort)
            except Exception as e:  # keep going; report precisely
                res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            if res.get("interrupted"):
                skipped.append(key)
            elif res.get("ok"):
                applied[key] = res["value"]
            else:
                failed[key] = {k: v for k, v in res.items() if k != "ok"}

        s = await self.screen()
        out: dict[str, Any] = {"ok": not failed and not skipped, "set_on_screen": applied}
        if failed:
            out["failed"] = failed
        if skipped:
            out["not_applied_user_interrupted"] = skipped
        if unknown:
            out["unknown_fields_ignored"] = unknown
        out["screen"] = self._summary(s)
        out["saved"] = False
        return out

    async def _set_text(self, key: str, value: str, should_abort: AbortCheck = lambda: False) -> dict:
        """Type one key at a time. Between keys the session can hold typing while the user talks;
        if they interrupted, the field gets its old value back and counts as not applied."""
        selector, label = TEXT_FIELDS[key]
        loc = self._main(selector)
        await loc.wait_for(state="visible", timeout=5000)
        await self._point(loc, label)
        before = await loc.input_value()
        await self.ui.pass_through(True)
        try:
            await loc.click(timeout=5000)
            await loc.fill("")
            for i, ch in enumerate(value):
                if await _aborted(should_abort):
                    await loc.fill(before)
                    await loc.dispatch_event("change")
                    return {"ok": False, "interrupted": True, "value": before}
                if i:
                    await asyncio.sleep(self.type_delay / 1000)
                await loc.press_sequentially(ch)  # non-US-keyboard letters (ü, ß, é) go in as text input
            await loc.dispatch_event("change")
        finally:
            await self.ui.pass_through(False)
        on_screen = await loc.input_value()
        if key == "phone":
            matches = _digits(on_screen) == _digits(value)
        elif key == "email":
            matches = _norm(on_screen) == _norm(value)
        else:  # names: exact, so "Muller" on screen never passes for "Müller"
            matches = unicodedata.normalize("NFC", on_screen) == value
        if not matches:
            return {"ok": False, "error": "Value on screen differs from what was typed.",
                    "typed": value, "on_screen": on_screen}
        return {"ok": True, "value": on_screen}

    async def _set_salutation(self, value: str) -> dict:
        value = SALUTATION_ALIASES.get(_norm(value).strip("."), value)
        select = self.page.locator('#main select[data-name="salutationName"]').first
        control = self._main('.field[data-name="name"] .selectize-control')
        if await control.count():
            await self._point(control, "Salutation")
        res = await select.evaluate(
            """(s, v) => {
                const opts = s.selectize ? Object.keys(s.selectize.options) : [...s.options].map(o => o.value);
                const norm = x => (x || '').toLowerCase().replace(/[^a-z]/g, '');
                const match = opts.find(o => norm(o) === norm(v));
                if (match === undefined) return { ok: false, options: opts.filter(Boolean) };
                if (s.selectize) s.selectize.setValue(match); else s.value = match;
                s.dispatchEvent(new Event('change', { bubbles: true }));
                return { ok: true, value: s.value };
            }""",
            value,
        )
        if not res["ok"]:
            return {"ok": False, "error": f"'{value}' is not a salutation option.", "options": res["options"]}
        return {"ok": True, "value": res["value"]}

    async def _set_account(self, name: str) -> dict:
        field = self.page.locator('#main .field[data-name="accounts"]').filter(visible=True).first
        existing = [t.replace("\xa0", " ").strip() for t in await field.locator(".link-item-name").all_inner_texts()]
        if name and any(_norm(e) == _norm(name) for e in existing):
            return {"ok": True, "value": ", ".join(existing)}
        # Replace whatever was linked before.
        clear = field.locator('a[data-action="clearLink"]')
        while await clear.count():
            await clear.first.click()
            await asyncio.sleep(0.15)
        if not name:
            return {"ok": True, "value": ""}

        inp = field.locator("input.main-element")
        await self._point(inp, "Accounts")
        await self.ui.pass_through(True)
        try:
            await inp.click()
            await inp.fill("")
            await inp.press_sequentially(name, delay=self.type_delay)
        finally:
            await self.ui.pass_through(False)
        sugg = self.page.locator(".autocomplete-suggestions .autocomplete-suggestion").filter(visible=True)
        options: list[str] = []
        try:
            await sugg.first.wait_for(state="visible", timeout=4000)
            await asyncio.sleep(0.5)  # let the filtered list settle
            options = [t.strip() for t in await sugg.all_inner_texts()]
        except PWTimeout:
            pass
        pick = next((i for i, o in enumerate(options) if _norm(o) == _norm(name)), None)
        if pick is None and len(options) == 1:
            pick = 0
        if pick is None:
            await inp.fill("")
            # Blur instead of pressing Escape: in EspoCRM, Esc means "Cancel the form".
            await inp.evaluate("el => el.blur()")
            if not options:
                return {"ok": False, "error": f"No account named '{name}' exists in the CRM. "
                                              "Accounts must already exist to be linked."}
            return {"ok": False, "error": f"Several accounts match '{name}'. Ask the user which one.",
                    "options": options[:8]}
        chosen = options[pick]
        await self._point(sugg.nth(pick), chosen)
        await sugg.nth(pick).click()
        await asyncio.sleep(0.3)
        linked = [t.replace("\xa0", " ").strip() for t in await field.locator(".link-item-name").all_inner_texts()]
        if not any(_norm(x) == _norm(chosen) for x in linked):
            return {"ok": False, "error": "Picked the account but it is not shown as linked.", "on_screen": linked}
        result: dict[str, Any] = {"ok": True, "value": ", ".join(linked)}
        if _norm(chosen) != _norm(name):
            result["note"] = f"Closest existing account was '{chosen}'."
        return result

    async def _close_dialog(self) -> None:
        cancel = self.page.locator('.modal.in .modal-footer button[data-name="cancel"]')
        if await cancel.count():
            await cancel.first.click()
            await asyncio.sleep(0.3)

    async def save_contact(self, create_even_if_duplicate: bool = False) -> dict:
        await self.ensure_logged_in()
        s = await self.screen()
        if s.get("dialog", {}).get("kind") == "duplicate_warning":
            if not create_even_if_duplicate:
                return self._duplicate_result(s)
            return await self._confirm_duplicate_create()
        if s.get("dialog"):
            return {"ok": False, "error": "A dialog is open on screen and blocks the form.",
                    "screen": self._summary(s)}
        if s["page"] not in FORM_PAGES:
            return {"ok": False, "error": f"No contact form is open (screen: {s['page']}).",
                    "screen": self._summary(s)}
        mode ="create" if s["page"] == "contact_create_form" else "edit"
        btn = self._main('.detail-button-container button[data-action="save"]')
        await self._click(btn, "Save")
        s = await self._await_save_outcome()
        if s.get("dialog", {}).get("kind") == "duplicate_warning":
            if create_even_if_duplicate:
                return await self._confirm_duplicate_create()
            return self._duplicate_result(s)
        return await self._save_result(s, mode)

    async def _confirm_duplicate_create(self) -> dict:
        btn = self.page.locator('.modal.in .modal-footer button[data-name="save"]').first
        await self._click(btn, "Create anyway")
        s = await self._await_save_outcome()
        return await self._save_result(s, "create")

    async def _await_save_outcome(self) -> dict:
        def settled(s: dict) -> bool:
            return (s["page"] == "contact_detail" and bool(s.get("record", {}).get("name"))) \
                or s.get("dialog", {}).get("kind") == "duplicate_warning" \
                or bool(s.get("validation_errors")) \
                or "not valid" in _norm(s.get("notification"))
        return await self._wait_for(settled, 15)

    def _duplicate_result(self, s: dict) -> dict:
        return {
            "ok": False,
            "status": "duplicate_warning",
            "saved": False,
            "message": "EspoCRM shows a dialog: 'The record you are creating might already exist'. "
                       "Nothing has been saved. Ask the user whether to create it anyway or go back.",
            "existing_matches": s["dialog"].get("matches", []),
        }

    async def _save_result(self, s: dict, mode: str) -> dict:
        if s["page"] == "contact_detail" and s.get("record", {}).get("name"):
            self.last_saved_id = s.get("record_id")
            return {
                "ok": True,
                "status": "saved" if mode == "create" else "changes_saved",
                "saved": True,
                "record_id": s.get("record_id"),
                "saved_record_on_screen": s["record"],
            }
        errors = s.get("validation_errors") or {}
        return {
            "ok": False,
            "status": "not_saved",
            "saved": False,
            "error": "EspoCRM rejected the save." if errors else "Save did not complete in time.",
            "validation_errors": errors,
            "screen": self._summary(s),
        }

    async def cancel_form(self) -> dict:
        await self.ensure_logged_in()
        s = await self.screen()
        if s.get("dialog"):
            await self._close_dialog()
            s = await self.screen()
        if s["page"] not in FORM_PAGES:
            return {"ok": True, "note": "No form was open; nothing to cancel.", "screen": self._summary(s)}
        btn = self._main(
            '.detail-button-container button[data-action="cancel"], '
            '.detail-button-container button[data-action="cancelEdit"]'
        )
        await self._click(btn, "Cancel")
        await asyncio.sleep(0.4)
        confirm = self.page.locator(".modal.in .modal-footer button").filter(
            has_text=re.compile(r"^(yes|ok|leave|discard|confirm)$", re.I))
        if await confirm.count():
            await confirm.first.click()
        s = await self._wait_for(lambda s: s["page"] not in FORM_PAGES, 8)
        return {"ok": s["page"] not in FORM_PAGES, "saved": False, "screen": self._summary(s)}

    async def edit_contact(self) -> dict:
        await self.ensure_logged_in()
        s = await self.screen()
        if s["page"] == "contact_edit_form":
            return {"ok": True, "note": "Already in edit mode.", "screen": self._summary(s)}
        if s["page"] != "contact_detail":
            return {"ok": False, "error": "Open a contact record first (open_contact).", "screen": self._summary(s)}
        btn = self._main('.detail-button-container button[data-action="edit"]')
        await self._click(btn, "Edit")
        s = await self._wait_for(lambda s: s["page"] == "contact_edit_form", 8)
        return {"ok": s["page"] == "contact_edit_form", "screen": self._summary(s)}

    async def open_contact(self, name: str | None = None, record_id: str | None = None) -> dict:
        await self.ensure_logged_in()
        if record_id:
            s = await self.screen()
            if s.get("record_id") != record_id:
                await self.page.evaluate("id => { location.hash = '#Contact/view/' + id; }", record_id)
            s = await self._wait_for(lambda s: s.get("record_id") == record_id
                                     and bool(s.get("record", {}).get("name")), 10)
            ok = s.get("record_id") == record_id and s["page"] == "contact_detail"
            return {"ok": ok, "screen": self._summary(s), **({} if ok else {"error": "Could not open that record."})}
        if not name:
            return {"ok": False, "error": "Give a name or a record_id."}

        r = await self.open_contacts_list()
        if not r["ok"]:
            return r
        box = self._main('input[data-name="textFilter"]')
        await self._point(box, "Search")
        await box.click()
        await box.fill("")
        await box.press_sequentially(name, delay=self.type_delay)
        await box.press("Enter")
        await asyncio.sleep(0.6)
        s = await self._wait_for(lambda s: any(_norm(name) in _norm(r["name"]) for r in s.get("rows", [])), 4)
        rows = s.get("rows", [])
        exact = [r for r in rows if _norm(r["name"]) == _norm(name)]
        if not exact:
            return {"ok": False, "error": f"No contact named exactly '{name}'.",
                    "similar": [r["name"] for r in rows][:6], "screen": self._summary(s)}
        target = exact[0]  # list is newest-first
        link = self.page.locator(f'#main .list-row[data-id="{target["id"]}"] td[data-name="name"] a').first
        await self._click(link, target["name"])
        s = await self._wait_for(lambda s: s.get("record_id") == target["id"]
                                 and bool(s.get("record", {}).get("name")), 10)
        out = {"ok": s["page"] == "contact_detail", "screen": self._summary(s)}
        if len(exact) > 1:
            out["note"] = f"{len(exact)} contacts share this name; opened the most recently created one."
        return out

    async def point_at(self, target: str) -> dict:
        await self.ensure_logged_in()
        if target not in POINT_TARGETS:
            return {"ok": False, "error": f"Unknown target. Use one of: {', '.join(POINT_TARGETS)}"}
        selector, label = POINT_TARGETS[target]
        loc = self.page.locator(selector).filter(visible=True).first
        if not await loc.count():
            s = await self.screen()
            return {"ok": False, "error": f"'{label}' is not visible on the current screen ({s['page']})."}
        await self._point(loc, label, hold=True)
        return {"ok": True, "pointed_at": label}

    # --------------------------------------------------------------- previews

    async def preview(self, tool: str, args: dict) -> None:
        """Point at what a tool is about to use while the agent is still talking."""
        try:
            s = await self.screen()
            target: tuple[str, str] | None = None
            if tool == "open_contacts_list":
                target = POINT_TARGETS["contacts_menu"]
            elif tool == "open_new_contact_form":
                target = POINT_TARGETS["create_contact_button" if s["page"] == "contact_list" else "contacts_menu"]
            elif tool == "save_contact":
                target = POINT_TARGETS["save_button"]
            elif tool == "cancel_form":
                target = POINT_TARGETS["cancel_button"]
            elif tool == "edit_contact":
                target = POINT_TARGETS["edit_button"]
            elif tool == "fill_contact_form":
                first = next((k for k in FIELD_ORDER if k in (args.get("fields") or {})), None)
                if first in TEXT_FIELDS:
                    target = ("#main " + TEXT_FIELDS[first][0], TEXT_FIELDS[first][1])
                elif first == "account":
                    target = POINT_TARGETS["account_field"]
                elif first == "salutation":
                    target = POINT_TARGETS["name_fields"]
            if target:
                loc = self.page.locator(target[0]).filter(visible=True).first
                if await loc.count():
                    await self._point(loc, target[1], hold=True)
        except Exception:
            pass  # a preview is cosmetic; never let it break the action
