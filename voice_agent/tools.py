"""Maps model tool calls onto EspoCRM driver actions, after checking the values make sense."""

from __future__ import annotations

import re
from typing import Any, Sequence

from .espo import FIELD_ORDER, AbortCheck, Espo

FIELD_NAMES = {
    "salutation": "salutation", "first_name": "first name", "last_name": "last name", "account": "account",
    "email": "email", "phone": "phone", "description": "description",
}

# Tools that only read or point don't wait for the agent to finish speaking.
# Pointing belongs *with* the sentence, and reading changes nothing on screen.
IMMEDIATE = {"get_screen", "point_at"}


def label(name: str, args: dict) -> str:
    if name == "fill_contact_form":
        fields = args.get("fields") or {}
        parts = [f"{FIELD_NAMES.get(k, k.replace('_', ' '))}: {v}" for k, v in fields.items()]
        parts += [f"clear {FIELD_NAMES.get(k, str(k).replace('_', ' '))}" for k in args.get("clear_fields") or []]
        return "Fill " + (", ".join(parts) if parts else "form")
    return {
        "get_screen": "Read the screen",
        "open_contacts_list": "Open Contacts",
        "open_new_contact_form": "Open a new contact form",
        "save_contact": "Click Save" + (" (create anyway)" if args.get("create_even_if_duplicate") else ""),
        "cancel_form": "Click Cancel",
        "edit_contact": "Click Edit",
        "open_contact": f"Open contact {args.get('name') or args.get('record_id') or ''}".strip(),
        "point_at": f"Point at {str(args.get('target', '')).replace('_', ' ')}",
    }.get(name, name)


# ---------------------------------------------------------------- value guards
# The model sometimes fills gaps itself: a made-up "Smith", or "please provide" typed into the
# phone field. The prompt forbids that, and these checks catch what slips through, before
# anything is typed. They look for placeholder shapes; they can't know a real-looking value was
# invented, which is why the prompt also makes the agent confirm values with the user.

# Values that are never real data, in any field.
_PLACEHOLDER = re.compile(
    r"^(?:n/?a|none|null|nil|unknown|unspecified|tbd|tba|tbc|placeholder|"
    r"x+|-+|\?+|\.+|_+|\*+|<.*>|\[.*\]|\{.*\})$", re.I)
# Values that read like an instruction or a description instead of data. Not checked for
# `description`, where free text such as "Please call after 5pm" is legitimate.
_PROMPT_LIKE = re.compile(
    r"^(?:(?:please\s+)?(?:provide|enter|insert|ask|fill\s+in|specify|type)\b.*"
    r"|not\s+(?:provided|given|specified|available|known|sure)"
    r"|to\s+be\s+(?:provided|confirmed|determined|added)"
    r"|(?:your|their|his|her|the\s+user'?s?|contact'?s?)\s+(?:first\s+|last\s+)?"
    r"(?:name|email|e-mail|phone|number|company|account|address).*)$", re.I)
_PROMPT_WORDS = re.compile(r"\b(?:please provide|unknown|placeholder|n/a|tbd)\b", re.I)
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def _value_problem(key: str, raw: Any) -> str | None:
    value = "" if raw is None else str(raw).strip()
    core = value.strip("\"'").rstrip(".!").strip()
    if not core:
        return "empty. To clear a field on purpose, list it in clear_fields instead."
    if _PLACEHOLDER.match(core) or (key != "description" and (_PROMPT_LIKE.match(core) or _PROMPT_WORDS.search(core))):
        return f"'{value}' looks like a placeholder, not something the user said."
    if key == "phone" and not re.search(r"\d", value):
        return f"'{value}' has no digits, so it is not a phone number."
    if key == "email" and not _EMAIL.fullmatch(value):
        return f"'{value}' is not a complete email address."
    return None


_NUMBER_RUN = re.compile(r"\+?\d[\d\s().-]*\d|\d")


def _typed_number(phone: Any, typed: Sequence[str]) -> bool:
    """True if the phone's digits are exactly a number the user typed (typed text is exact, no read-back)."""
    digits = re.sub(r"\D", "", str(phone))
    return bool(digits) and any(
        re.sub(r"\D", "", run) == digits for text in typed for run in _NUMBER_RUN.findall(text))


def validate(name: str, args: dict, typed: Sequence[str] = ()) -> dict[str, Any] | None:
    """Return a rejection for the model if the call must not run, otherwise None.

    `typed`: the user's typed messages. A phone number typed there needs no spoken read-back.
    """
    if name != "fill_contact_form":
        return None
    fields = args.get("fields") or {}
    clear = args.get("clear_fields") or []
    problems: dict[str, str] = {}
    for key, raw in fields.items():
        if key in FIELD_ORDER and (p := _value_problem(key, raw)):
            problems[key] = p
    if ("phone" in fields and "phone" not in problems and not args.get("phone_confirmed_by_user")
            and not _typed_number(fields["phone"], typed)):
        problems["phone"] = ("Not confirmed yet. If the user typed the number, use exactly the digits they typed. "
                             "If they said it, read it back in digit groups exactly as they said it, wait for a "
                             "yes, then call again with phone_confirmed_by_user=true.")
    bad_clear = [k for k in clear if k not in FIELD_ORDER]
    if bad_clear:
        problems["clear_fields"] = f"Unknown fields: {', '.join(map(str, bad_clear))}."
    if not fields and not clear:
        problems["fields"] = "Nothing to fill."
    if not problems:
        return None
    return {
        "ok": False,
        "status": "rejected",
        "error": "Nothing was typed. Some values are not real values from the user, or need confirming.",
        "invalid_fields": problems,
        "what_to_do": "Ask the user for these values (or confirm them), then call fill_contact_form again "
                      "with only what the user actually said.",
    }


async def execute(espo: Espo, name: str, args: dict, should_abort: AbortCheck,
                  typed: Sequence[str] = ()) -> dict[str, Any]:
    rejected = validate(name, args, typed)
    if rejected:
        return rejected
    try:
        return await _execute(espo, name, args, should_abort)
    except Exception as e:
        # Keep errors short and add what is on screen, so the model can explain and recover.
        out: dict[str, Any] = {"ok": False, "error": f"{type(e).__name__}: {str(e).splitlines()[0][:200]}"}
        try:
            out["screen"] = espo._summary(await espo.screen())
        except Exception:
            pass
        return out


async def _execute(espo: Espo, name: str, args: dict, should_abort: AbortCheck) -> dict[str, Any]:
    if name == "get_screen":
        return await espo.get_screen()
    if name == "open_contacts_list":
        return await espo.open_contacts_list()
    if name == "open_new_contact_form":
        return await espo.open_new_contact_form()
    if name == "fill_contact_form":
        fields = dict(args.get("fields") or {})
        fields.update({k: "" for k in args.get("clear_fields") or []})  # an empty value clears the field
        return await espo.fill_contact_form(fields, should_abort)
    if name == "save_contact":
        return await espo.save_contact(bool(args.get("create_even_if_duplicate")))
    if name == "cancel_form":
        return await espo.cancel_form()
    if name == "edit_contact":
        return await espo.edit_contact()
    if name == "open_contact":
        return await espo.open_contact(args.get("name"), args.get("record_id"))
    if name == "point_at":
        return await espo.point_at(str(args.get("target", "")))
    return {"ok": False, "error": f"Unknown tool {name}"}
