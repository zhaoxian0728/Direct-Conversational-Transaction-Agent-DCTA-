"""F2: fixed-code checks for the confirmation edit form. Pure functions: no database, no LLM.

The customer types From, Amount and Note into a form built by fixed code. Everything is validated here before
the orchestrator rebuilds the draft and re-runs the validator and risk engine. Note = `TransactionDraft.reference`.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from . import config, shield
from .bank import BankView
from .models import EditRecord, TransactionDraft
from .money import display, fmt, to_cents
from .resolver import account_option

MAX_AMOUNT_CENTS = 99_999_999_999          # 999,999,999.99 (GUESS, open: docs/10)
# GUESS (open, docs/10): letters, digits, space and a few punctuation marks. No markup, quotes or control characters.
NOTE_CHARS = re.compile(r"[A-Za-z0-9 .,\-'/&()#:]*")
_AMOUNT = re.compile(r"\d{1,3}(,\d{3})+(\.\d{1,2})?|\d+(\.\d{1,2})?")


class EditRejected(Exception):
    """The edit is refused; nothing changed. `field` tells the form where to show the message."""

    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field, self.message = field, message


def parse_amount(text: str) -> int:
    """'250', '1,250.5', ' 250.00 ' -> cents. Above zero, at most 2 decimals, no sign, no exponent."""
    raw = (text or "").strip().replace(" ", "")
    if raw.upper().startswith("S$"):
        raw = raw[2:]
    if not _AMOUNT.fullmatch(raw):
        raise EditRejected("amount", "Enter an amount like 250.00, with at most 2 decimals.")
    try:
        cents = to_cents(Decimal(raw.replace(",", "")))
    except (InvalidOperation, ValueError):
        raise EditRejected("amount", "Enter an amount like 250.00, with at most 2 decimals.")
    if cents <= 0:
        raise EditRejected("amount", "The amount must be more than zero.")
    if cents > MAX_AMOUNT_CENTS:
        raise EditRejected("amount", "That amount is too large.")
    return cents


def clean_note(text: str) -> str | None:
    """Trimmed note, or None when empty. At most EDIT_NOTE_MAX characters of the allowed set; not an instruction."""
    note = re.sub(r"\s+", " ", text or "").strip()
    if not note:
        return None
    if len(note) > config.EDIT_NOTE_MAX:
        raise EditRejected("note", f"The note can be at most {config.EDIT_NOTE_MAX} characters.")
    if not NOTE_CHARS.fullmatch(note):
        raise EditRejected("note", "The note can use letters, numbers, spaces and . , - ' / & ( ) # : only.")
    if shield.screen(note):
        raise EditRejected("note", "That note can't be used. Please reword it.")
    return note


def apply_edit(draft: TransactionDraft, bank: BankView, source_account: str | None = None, amount: str | None = None,
               note: str | None = None, note_given: bool = False) -> tuple[TransactionDraft, list[EditRecord]]:
    """Return the edited copy of one draft and what changed. Raises EditRejected; the original is never touched.

    `source_account` is an account id; it must be one of this customer's own accounts (`bank` is loaded for the
    session's customer, never from the request). Unchanged values are not recorded as edits.
    """
    if draft.action == "add_payee":
        raise EditRejected("draft", "Saving a payee can't be edited. Cancel and ask again.")
    update: dict = {}
    records: list[EditRecord] = []

    if source_account is not None and source_account != draft.source_account_id:
        acct = next((a for a in bank.accounts if a.account_id == source_account), None)
        if acct is None:
            raise EditRejected("source_account", "Choose one of your own accounts.")
        if draft.action == "own_transfer" and acct.account_id == draft.payee_id:
            raise EditRejected("source_account", "From and To can't be the same account.")
        update.update(source_account_id=acct.account_id, source_account=account_option(acct))
        records.append(EditRecord(draft_id=draft.draft_id, field="source_account",
                                  before=draft.source_account_id, after=acct.account_id))

    if amount is not None:
        cents = parse_amount(amount)
        if cents != to_cents(draft.amount):
            update["amount"] = float(fmt(cents))
            records.append(EditRecord(draft_id=draft.draft_id, field="amount", before=fmt(to_cents(draft.amount)),
                                      after=fmt(cents)))

    if note_given:
        new_note = clean_note(note or "")
        if new_note != (draft.reference or None):
            update["reference"] = new_note
            records.append(EditRecord(draft_id=draft.draft_id, field="reference", before=draft.reference, after=new_note))

    if not records:
        raise EditRejected("draft", "Nothing was changed.")
    edited = list(dict.fromkeys(draft.edited + [r.field for r in records]))
    return draft.model_copy(update={**update, "edited": edited}), records


def cap_message(payee: str, cap_cents: int, left_cents: int, hours: int, until: str) -> str:
    """b6b wording for the new-payee cap, built by fixed code."""
    return (f"{payee} is a new payee, so the limit is {display(cap_cents)} for the first {hours} hours. "
            f"Enter {display(max(left_cents, 0))} or less, or send the rest after {until}.")
