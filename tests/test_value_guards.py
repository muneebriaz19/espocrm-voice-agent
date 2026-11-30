"""Value guards: fill_contact_form must not type placeholders, digit-less or unconfirmed phone numbers.

No network, browser or API key needed:  python tests/test_value_guards.py  (or python -m pytest tests)
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from voice_agent import tools  # noqa: E402


def fill(fields: dict, **extra) -> dict:
    return {"fields": fields, **extra}


def test_placeholders_are_rejected():
    for value in ["please provide", "Please provide.", "unknown", "N/A", "n/a", "", "   ", "TBD",
                  "<last name>", "[phone]", "your email", "not provided", "???"]:
        r = tools.validate("fill_contact_form", fill({"last_name": value}))
        assert r and r["status"] == "rejected" and "last_name" in r["invalid_fields"], value


def test_real_values_pass():
    r = tools.validate("fill_contact_form", fill(
        {"first_name": "Aoife", "last_name": "O'Brien", "email": "aoife@example.ie",
         "description": "Please call after 5pm"}))
    assert r is None, r


def test_phone_without_digits_is_rejected():
    r = tools.validate("fill_contact_form", fill({"phone": "please provide"}, phone_confirmed_by_user=True))
    assert r and "phone" in r["invalid_fields"]
    r = tools.validate("fill_contact_form", fill({"phone": "five five five"}, phone_confirmed_by_user=True))
    assert r and "no digits" in r["invalid_fields"]["phone"]


def test_phone_needs_confirmation_after_read_back():
    r = tools.validate("fill_contact_form", fill({"phone": "415 555 0132"}))
    assert r and "Not confirmed" in r["invalid_fields"]["phone"]
    assert tools.validate("fill_contact_form", fill({"phone": "415 555 0132"}, phone_confirmed_by_user=True)) is None


def test_typed_phone_needs_no_read_back():
    typed = ["Her name is Adaeze Okafor, phone 415-555-0132, email ada@example.com"]
    assert tools.validate("fill_contact_form", fill({"phone": "415-555-0132"}), typed) is None
    assert tools.validate("fill_contact_form", fill({"phone": "4155550132"}), typed) is None, "same digits"
    for changed in ["+1 415 555 0132", "415 555 013", "555"]:  # added, dropped or partial digits
        r = tools.validate("fill_contact_form", fill({"phone": changed}), typed)
        assert r and "phone" in r["invalid_fields"], changed


def test_one_bad_value_rejects_the_whole_call_and_nothing_is_typed():
    class NoTyping:
        async def fill_contact_form(self, fields, should_abort):
            raise AssertionError("nothing may be typed when a value is rejected")

    r = asyncio.run(tools.execute(NoTyping(), "fill_contact_form",  # type: ignore[arg-type]
                                  fill({"first_name": "Dana", "last_name": "Smith", "phone": "please provide"},
                                       phone_confirmed_by_user=True), lambda: False))
    assert r["ok"] is False and r["status"] == "rejected" and list(r["invalid_fields"]) == ["phone"]


def test_clearing_is_explicit():
    assert tools.validate("fill_contact_form", fill({}, clear_fields=["phone"])) is None
    r = tools.validate("fill_contact_form", fill({}, clear_fields=["shoe_size"]))
    assert r and "clear_fields" in r["invalid_fields"]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("PASS", name)
