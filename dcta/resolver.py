"""Deterministic resolution of parsed intents into drafts, or into clarifying questions.

The parser only names things ("John", "my savings", "9123 4567"); this module maps names to
real ids using the customer's own data. A name that matches several entries, or none, becomes
a question, never a guess.
"""
from __future__ import annotations

import re
import uuid
from collections.abc import Collection

from .bank import BankView
from .models import Account, Clarification, ParsedIntent, Payee, TransactionDraft
from .money import from_cents, to_cents
from .numbers import extract_amounts, extract_proxies, is_bare_small_word_amount, normalise_proxy

# If a bare spoken amount ("fifty") is this many times smaller than what the customer usually
# sends that payee, ask whether they meant thousands. Open (docs/10): illustrative threshold.
# "Usually" = median of the payee's last HISTORY_N payments (the data get_payee_history returns).
MAGNITUDE_GAP = 20
KIND_FOR_ACTION = {"payee_transfer": "person", "bill_payment": "biller", "card_payment": "card"}
ACTION_FOR_KIND = {"person": "payee_transfer", "biller": "bill_payment", "card": "card_payment"}


def _norm(s: str) -> str:
    s = re.sub(r"\s+", " ", re.sub(r"[^a-z ]", " ", s.lower())).strip()
    return re.sub(r"^(?:to\s+)?(?:my|the)\s+", "", s)


def _matches(name: str, aliases: list[str], display: str) -> bool:
    n = _norm(name)
    return bool(n) and (n in aliases or f"my {n}" in aliases or n == _norm(display) or n in [_norm(a) for a in aliases])


def payee_option(p: Payee) -> str:
    return f"{p.display_name} ({p.bank} {p.account_masked})"


def account_option(a: Account) -> str:
    return f"{a.name} ({a.masked})"


def paynow_display(proxy: str) -> str:
    return f"+65 {proxy[:4]} {proxy[4:]}" if re.fullmatch(r"[89]\d{7}", proxy) else proxy


def _implausibly_small(amount_text: str, amount: float, payee: Payee, bank: BankView) -> bool:
    """A bare number word at least MAGNITUDE_GAP times below the payee's typical amount."""
    if not is_bare_small_word_amount(amount_text):
        return False
    return bank.typical_cents(payee.payee_id) >= to_cents(round(amount, 2)) * MAGNITUDE_GAP


def _new_draft(**kw) -> TransactionDraft:
    return TransactionDraft(draft_id=f"D-{uuid.uuid4().hex[:8]}", **kw)


def resolve(intents: list[ParsedIntent], answers: dict[str, str], bank: BankView,
            typed_answers: Collection[str] = ()) -> tuple[list[TransactionDraft], list[Clarification]]:
    """`answers`: click answers by clarification_id. `typed_answers`: ids the customer answered by typing
    (those answers are already in the re-parsed intents). A typed reply to the amount question counts as
    the customer's confirmation, so the 50 vs 50,000 question is not asked again for that intent."""
    accounts, payees, paynow = bank.accounts, bank.payees, bank.paynow
    drafts: list[TransactionDraft] = []
    questions: list[Clarification] = []

    for i, intent in enumerate(intents):
        asked_before = len(questions)
        ask = lambda field, q, opts: questions.append(Clarification(  # noqa: E731
            clarification_id=f"c{i}-{field}", intent_index=i, field=field, question=q, options=opts))

        if answers.get(f"c{i}-other") == "Drop this payment":
            continue

        # ---------- destination ----------
        dest_payee: Payee | None = None
        dest_account: Account | None = None
        proxy: str | None = None
        action = intent.action

        if action == "paynow":
            proxy = normalise_proxy(answers.get(f"c{i}-payee") or intent.paynow_proxy or "")
            if not proxy:
                found = extract_proxies(intent.payee_name or "")
                proxy = found[0] if found else ""
            if not proxy:
                ask("payee", "Which mobile number, NRIC/FIN or UEN should I PayNow to?", [])
            elif proxy not in paynow:
                ask("payee", f"{paynow_display(proxy)} isn't registered with PayNow. Please say the number again.", [])
                proxy = None
        else:
            cid = f"c{i}-payee"
            if cid in answers:
                dest_payee = next((p for p in payees if payee_option(p) == answers[cid]), None)
                dest_account = next((a for a in accounts if account_option(a) == answers[cid]), None)
            if not (dest_payee or dest_account) and intent.payee_ref:
                # A ref the parser got from a lookup tool. Re-checked here: it must be one of this
                # customer's own entries, and the Validation Agent still checks it was named.
                if action == "own_transfer":
                    dest_account = next((a for a in accounts if a.account_id == intent.payee_ref), None)
                else:
                    dest_payee = next((p for p in payees if p.payee_id == intent.payee_ref), None)
            if not (dest_payee or dest_account):
                if action == "own_transfer":
                    accts = [a for a in accounts if _matches(intent.payee_name, a.aliases, a.name)]
                    if len(accts) == 1:
                        dest_account = accts[0]
                    else:
                        # several matches: only those; none: the customer's own accounts (never the payee list)
                        ask("payee", "Which of your accounts should receive this?", [account_option(a) for a in (accts or accounts)])
                else:
                    cands = [p for p in payees if _matches(intent.payee_name, p.aliases, p.display_name)]
                    same_kind = [p for p in cands if p.kind == KIND_FOR_ACTION[action]]
                    cands = same_kind or cands
                    if len(cands) == 1:
                        dest_payee = cands[0]
                    else:
                        # Options are only the payees that match what was heard. No match: no options, the
                        # customer types or says who (never the whole payee list).
                        if cands:
                            q = f"You have {len(cands)} saved payees called '{intent.payee_name}'. Which one?"
                        elif intent.payee_name:
                            q = f"I couldn't find '{intent.payee_name}' in your saved payees. Who should receive this?"
                        else:
                            q = "Who should receive this payment?"
                        ask("payee", q, [payee_option(p) for p in cands])
            if dest_payee:
                action = ACTION_FOR_KIND[dest_payee.kind]   # the saved payee's type decides the rail
            elif dest_account:
                action = "own_transfer"

        # ---------- source account ----------
        source: Account | None = None
        sid = f"c{i}-source"
        if sid in answers:
            source = next((a for a in accounts if account_option(a) == answers[sid]), None)
        elif intent.from_account_ref and any(a.account_id == intent.from_account_ref for a in accounts):
            source = bank.account_by_id(intent.from_account_ref)
        elif intent.from_account:
            srcs = [a for a in accounts if _matches(intent.from_account, a.aliases, a.name)]
            if len(srcs) == 1:
                source = srcs[0]
            else:
                ask("source", f"Which account should I pay from? (I heard '{intent.from_account}')", [account_option(a) for a in accounts])
        else:
            source = bank.account_by_id(bank.default_source)
            if dest_account and dest_account.account_id == source.account_id:
                source = next(a for a in accounts if a.account_id != dest_account.account_id)

        # ---------- amount ----------
        amount, heard_amount = intent.amount, intent.amount_text
        aid = f"c{i}-amount"
        dest_name = dest_payee.display_name if dest_payee else (dest_account.name if dest_account else (paynow_display(proxy) if proxy else intent.payee_name or "this payee"))
        if aid in answers:
            parsed = extract_amounts(answers[aid])
            amount, heard_amount = (parsed[0][0], answers[aid]) if parsed else (None, "")
            if amount is None:
                ask("amount", f"Sorry, I didn't catch an amount. How much should I send to {dest_name}?", [])
        elif amount is None or amount <= 0:
            ask("amount", f"How much should I send to {dest_name}?", [])
        elif dest_payee and aid not in typed_answers and _implausibly_small(intent.amount_text, amount, dest_payee, bank):
            typical = from_cents(bank.typical_cents(dest_payee.payee_id))
            ask("amount", f"You said '{intent.amount_text}'. You usually send {dest_payee.display_name} about SGD {typical:,.0f}. Which amount did you mean?",
                [f"SGD {amount:,.2f}", f"SGD {amount * 1000:,.2f}"])

        # ---------- parser-flagged ambiguity ----------
        oid = f"c{i}-other"
        if intent.ambiguity and len(questions) == asked_before and oid not in answers and not any(k.startswith(f"c{i}-") for k in answers):
            ask("other", intent.ambiguity, [f"Send SGD {amount:,.2f} to {dest_name}" if amount else "Continue", "Drop this payment"])

        if len(questions) > asked_before:
            continue

        # ---------- build the draft ----------
        common = dict(amount=round(amount, 2), currency=intent.currency or "SGD",
                      source_account_id=source.account_id, source_account=account_option(source),
                      reference=intent.reference, heard_payee=intent.payee_name or (intent.paynow_proxy or ""), heard_amount=heard_amount)
        if action == "paynow":
            drafts.append(_new_draft(action="paynow", rail="PayNow", payee_id=f"PN-{proxy}",
                                     payee_display=f"{paynow[proxy][0]} (PayNow)", payee_account_masked=paynow_display(proxy), **common))
        elif dest_account:
            drafts.append(_new_draft(action="own_transfer", rail="Internal", payee_id=dest_account.account_id,
                                     payee_display=dest_account.name, payee_account_masked=dest_account.masked, **common))
        else:
            rail = {"biller": "Bill payment", "card": "Card payment"}.get(dest_payee.kind) or ("Internal" if dest_payee.bank == "VoicePay" else "FAST")
            drafts.append(_new_draft(action=action, rail=rail, payee_id=dest_payee.payee_id, payee_display=dest_payee.display_name,
                                     payee_account_masked=f"{dest_payee.bank} {dest_payee.account_masked}", **common))
    return drafts, questions
