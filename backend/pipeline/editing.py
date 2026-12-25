"""F2: fixed-code checks for the confirmation edit form. Pure functions: no database, no LLM.

The customer types From, Amount and Note into a form built by fixed code. Everything is validated here before
the orchestrator rebuilds the draft and re-runs the validator and risk engine. Note = `TransactionDraft.reference`.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from backend.bank.new_payee import BANKS, NOT_ON_PAYNOW, account_payee_id, classify_number, masked_account
from backend.bank.queries import BankView
from backend.pipeline.offline import shield
from backend.pipeline.resolver import account_option, number_warning
from backend.shared import config
from backend.shared.models import EditRecord, TransactionDraft
from backend.shared.money import display, fmt, to_cents
from backend.shared.numbers import normalise_proxy
from backend.shared.paynow import display_proxy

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


def edit_recipient(draft: TransactionDraft, bank: BankView, number: str, bank_name: str | None,
                   name_ok: str | None = None) -> tuple[dict, str, str]:
    """F3: a new PayNow number or account number for a one-time recipient. Returns (field updates, masked before,
    masked after) or raises EditRejected. A PayNow number is looked up again (it must be registered); the kind of
    number can't change (cancel and ask again), and a saved payee's number can't be edited here. `name_ok`: the number whose name
    warning the customer ticked."""
    if not draft.one_time:
        raise EditRejected("recipient", "Only a one-time recipient's number can be changed here.")
    found = classify_number(number, "account" if draft.action == "account_transfer" else None)
    if draft.action == "account_transfer" and classify_number(number)["type"] in ("mobile", "nric", "uen", "vpa"):
        raise EditRejected("recipient", "That is a PayNow number. To pay by PayNow, cancel and ask again.")
    if found["problem"] or found["type"] is None:
        raise EditRejected("recipient", found["problem"] or "That number can't be used.")
    value = found["value"]
    if draft.action == "paynow":
        if found["type"] == "account":
            raise EditRejected("recipient", "That is a bank account number. To pay a bank account, cancel and ask again.")
        if value not in bank.paynow:
            raise EditRejected("recipient", NOT_ON_PAYNOW)
        warning = number_warning(draft.payee_display, value, bank)
        if warning and draft.payee_id != f"PN-{value}" and normalise_proxy(name_ok or "") != value:
            raise EditRejected("name_ok", warning)
        update = {"payee_id": f"PN-{value}", "payee_account_masked": display_proxy(value), "recipient": {"proxy": value},
                  "registered_name": bank.paynow[value][0]}
        return update, draft.payee_account_masked, display_proxy(value)
    new_bank = bank_name or (draft.recipient or {}).get("bank", "")
    if new_bank not in BANKS:
        raise EditRejected("recipient", "Choose one of the banks in the list.")
    update = {"payee_id": account_payee_id(new_bank, value), "payee_account_masked": masked_account(new_bank, value),
              "rail": "Internal" if new_bank == "VoicePay" else "FAST", "recipient": {"bank": new_bank, "account": value}}
    if draft.payee_display == draft.payee_account_masked:        # v3: no name was given, so the masked account is what is shown
        update["payee_display"] = update["payee_account_masked"]
    return update, draft.payee_account_masked, masked_account(new_bank, value)


def apply_edit(draft: TransactionDraft, bank: BankView, source_account: str | None = None, amount: str | None = None,
               note: str | None = None, note_given: bool = False, recipient: str | None = None,
               recipient_bank: str | None = None, name_ok: str | None = None) -> tuple[TransactionDraft, list[EditRecord]]:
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

    if recipient is not None and (recipient.strip() or recipient_bank):
        changes, before, after = edit_recipient(draft, bank, recipient, recipient_bank, name_ok)
        if changes["payee_id"] != draft.payee_id:
            update.update(changes)
            records.append(EditRecord(draft_id=draft.draft_id, field="recipient", before=before, after=after))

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


# Which draft fields an entry in `edited` covers.
_COVERS = {"source_account": ("source_account_id", "source_account"), "amount": ("amount",), "reference": ("reference",),
           "recipient": ("payee_id", "payee_display", "payee_account_masked", "recipient", "rail", "registered_name")}


def recalculate(drafts: list[TransactionDraft], cents: dict[str, int]) -> list[TransactionDraft]:
    """Pipeline v3: the drafts with the amounts code worked out again (`cents`: draft_id -> cents)."""
    return [d if cents.get(d.draft_id, to_cents(d.amount)) == to_cents(d.amount)
            else d.model_copy(update={"amount": float(fmt(cents[d.draft_id]))}) for d in drafts]


def unedited_problems(drafts: list[TransactionDraft], originals: list[TransactionDraft], recalculated: set[str]) -> list[str]:
    """Pipeline v3: fields that differ from the first confirmed drafts although the customer did not edit them. `recalculated`: the
    drafts whose amount follows from an edited one."""
    first = {o.draft_id: o for o in originals}
    if [d.draft_id for d in drafts] != [o.draft_id for o in originals]:
        return ["the payments are not the ones first confirmed"]
    out = []
    for d in drafts:
        free = {"edited"}.union(*(_COVERS[e] for e in d.edited)) | ({"amount"} if d.draft_id in recalculated else set())
        now, then = d.model_dump(exclude=free), first[d.draft_id].model_dump(exclude=free)
        out += [f"{d.draft_id}: {k} changed" for k in now if now[k] != then[k]]
    return out


def cap_message(payee: str, cap_cents: int, left_cents: int, hours: int, until: str) -> str:
    """b6b wording for the new-payee cap, built by fixed code."""
    return (f"{payee} is a new payee, so the limit is {display(cap_cents)} for the first {hours} hours. "
            f"Enter {display(max(left_cents, 0))} or less, or send the rest after {until}.")
