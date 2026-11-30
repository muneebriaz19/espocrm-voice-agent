"""Drives the contact workflow through the same tool layer the agent uses, with no voice or LLM.

It checks the browser half against the live demo: navigation, typing, corrections, partial
fills after an interruption, saving, duplicate and validation handling, editing and search.
"""

from __future__ import annotations

import json
import time

from .app import open_browser
from .config import Config
from .espo import Espo
from .overlay import Overlay


async def run_selftest(cfg: Config, headless: bool = False) -> int:
    failures: list[str] = []

    def check(name: str, cond: bool, data: dict) -> None:
        print(f"{'PASS' if cond else 'FAIL'}  {name}")
        if not cond:
            failures.append(name)
            print("      " + json.dumps(data, ensure_ascii=False)[:900])

    tag = time.strftime("%H%M%S")
    last = f"Lovelace{tag}"
    async with open_browser(cfg, headless=headless) as (_ctx, page):
        ui = Overlay(page)
        espo = Espo(page, ui, cfg.espo_url, cfg.type_delay_ms)
        await espo.login()

        r = await espo.open_new_contact_form()
        check("open new contact form (via Contacts > Create Contact)", r["ok"], r)

        r = await espo.fill_contact_form({
            "salutation": "Ms", "first_name": "Ada", "last_name": last,
            "email": f"ada.{tag}@example.com", "phone": "+1 415 555 0134", "account": "AFP Supply",
        })
        check("fill salutation, names, email, phone, account", r["ok"], r)

        r = await espo.fill_contact_form({"first_name": "Augusta"})
        form = r["screen"].get("form", {})
        check("correction before save changes only first name",
              r["ok"] and form.get("first_name") == "Augusta" and form.get("last_name") == last, r)

        def abort_after(n: int):  # the check runs before each field and before each keystroke
            calls = iter([False] * n)
            return lambda: next(calls, True)

        r = await espo.fill_contact_form({"first_name": "Augusta", "description": "should not be typed"},
                                         should_abort=abort_after(1 + len("Augusta")))
        check("interruption mid-fill reports skipped fields",
              r.get("not_applied_user_interrupted") == ["description"]
              and not r["screen"]["form"].get("description"), r)

        r = await espo.fill_contact_form({"first_name": "Augustina"}, should_abort=abort_after(4))
        check("interruption mid-field restores the old value",
              r.get("not_applied_user_interrupted") == ["first_name"]
              and r["screen"]["form"].get("first_name") == "Augusta", r)

        r = await espo.fill_contact_form({"last_name": f"Müller-Øst Straße é {tag}"})
        form = r["screen"].get("form", {})
        check("non-ASCII letters typed and read back exactly",
              r["ok"] and form.get("last_name") == f"Müller-Øst Straße é {tag}", r)
        r = await espo.fill_contact_form({"last_name": last})
        check("plain spelling replaces the special one", r["ok"] and r["screen"]["form"].get("last_name") == last, r)

        r = await espo.fill_contact_form({"account": "Zzqx No Such Company"})
        check("unknown account is reported, not invented", not r["ok"] and "account" in r.get("failed", {}), r)

        r = await espo.save_contact()
        rec = r.get("saved_record_on_screen", {})
        check("save creates record and reads it back",
              r.get("status") == "saved" and f"Augusta {last}" in rec.get("name", ""), r)
        record_id = r.get("record_id")

        r = await espo.edit_contact()
        check("edit saved contact", r["ok"], r)
        r = await espo.fill_contact_form({"phone": "+1 415 555 0199"})
        r2 = await espo.save_contact()
        check("save edited phone", r2.get("status") == "changes_saved"
              and "0199" in r2.get("saved_record_on_screen", {}).get("phone", "").replace(" ", ""), r2)

        r = await espo.open_contact(name=f"Augusta {last}")
        check("find contact via list search", r["ok"] and r["screen"].get("record_id") == record_id, r)

        r = await espo.open_new_contact_form()
        await espo.fill_contact_form({"first_name": "Augusta", "last_name": last})
        r = await espo.save_contact()
        check("duplicate warning detected, nothing saved", r.get("status") == "duplicate_warning", r)
        r = await espo.cancel_form()
        check("cancel discards the duplicate form", r["ok"], r)

        await espo.open_new_contact_form()
        await espo.fill_contact_form({"first_name": "NoLastName"})
        r = await espo.save_contact()
        check("missing last name -> validation error", r.get("status") == "not_saved"
              and r.get("validation_errors"), r)
        await espo.cancel_form()

        r = await espo.point_at("contacts_menu")
        check("point_at highlights an element", r["ok"], r)
        ui.close()

    print(f"\n{'ALL PASSED' if not failures else f'{len(failures)} FAILED'}")
    return 1 if failures else 0
