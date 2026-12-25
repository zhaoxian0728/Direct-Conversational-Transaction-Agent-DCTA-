"""Validation Agent: an independent, read-only auditor.

It shares no code path with the LLM. It receives only (a) the customer's own words and
(b) the final drafts, and checks that every draft is grounded in those words. Any failed
check freezes the session: nothing can be confirmed or signed.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict

from backend.bank.new_payee import (
    BANKS,
    PAYNOW_BANK,
    account_digits,
    account_payee_id,
    account_problem,
    bank_in,
    card_digits,
    details_problem,
    find_accounts,
    method_of,
)
from backend.bank.queries import BankView
from backend.shared.models import Check, TransactionDraft, ValidationReport
from backend.shared.money import display, to_cents
from backend.shared.numbers import blank_proxies, extract_amount_spans, extract_amounts, extract_proxies, proxy_spans, show_amount
from backend.shared.paynow import format_problem

CURRENCY_WORDS = {"USD": ["usd", "us dollar", "us$"], "MYR": ["myr", "ringgit", "rm"]}
EXPECTED_RAIL = {"own_transfer": {"Internal"}, "payee_transfer": {"Internal", "FAST", "PayNow"},
                 "paynow": {"PayNow"}, "bill_payment": {"Bill payment"}, "card_payment": {"Card payment"},
                 "add_payee": {"Payee setup"}, "account_transfer": {"Internal", "FAST"}}


# Checks that look for a value in the customer's words. In live mode backend/pipeline/validation/proof.py takes their place.
WORD_CHECKS = {"amount_grounded", "payee_grounded", "source_grounded", "bank_grounded", "one_time_name_grounded", "new_payee_name_grounded",
               "new_payee_account_grounded", "new_payee_biller_grounded", "new_payee_bank_grounded"}

# Clause boundaries for `pairing`: commas/periods not inside a number, semicolons, and joining words.
_CLAUSE_BREAK = re.compile(r",(?!\d)|;|\.(?!\d)|\band\b|\bthen\b|\balso\b")


def _said(low: str, names: list[str]) -> bool:
    return any(f" {re.sub(r'[^a-z0-9 ]', ' ', n.lower()).strip()} " in low for n in names)


def payee_names(d: TransactionDraft, bank: BankView) -> list[str]:
    """Words that name this draft's destination: PayNow number, own account or saved payee names."""
    if d.action == "paynow":
        return [d.payee_id.removeprefix("PN-")]
    if d.one_time and d.payee_display == d.payee_account_masked:       # no name was given: the account number says who it is
        return [account_digits((d.recipient or {}).get("account"))]
    if d.one_time:                       # F3: not a saved payee; the customer's name for them
        return [d.payee_display]
    if d.action == "own_transfer":
        a = bank.account_by_id(d.payee_id)
        return a.aliases + [a.name]
    p = bank.payee_by_id(d.payee_id)
    return p.aliases + [p.display_name]


def _name_spans(segment: str, d: TransactionDraft, bank: BankView) -> list[tuple[int, int]]:
    if d.action == "paynow":
        proxy = d.payee_id.removeprefix("PN-")
        return [(a, b) for p, a, b in proxy_spans(segment) if p == proxy]
    norm = re.sub(r"[^a-z0-9]", " ", segment.lower())          # same length as segment
    spans = []
    for name in payee_names(d, bank):
        n = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]", " ", name.lower())).strip()
        if n:
            spans += [(m.start(), m.end()) for m in re.finditer(rf"(?<![a-z0-9]){re.escape(n)}(?![a-z0-9])", norm)]
    return spans


def _pairing(user_words: list[str], drafts: list[TransactionDraft], bank: BankView) -> list[tuple[bool, str]]:
    # add_payee moves no money: no amount to pair. An amount typed in the edit form (F2) is not in the words.
    drafts = [d for d in drafts if d.action != "add_payee" and "amount" not in d.edited]
    return _pair_payments(user_words, drafts, bank)


def _check_new_payee(d: TransactionDraft, text: str, low: str, bank: BankView, add) -> None:
    """add_payee: well formed, new, and every detail the chosen method needs said or typed by the customer."""
    np = d.new_payee or {}
    name = np.get("name", "")
    problem = details_problem(np, bank.billers) if np else "missing new payee details"
    add("new_payee_format", problem is None, f"New payee {name}: details are well formed" if problem is None
        else f"New payee in draft isn't well formed ({problem}).")
    add("new_payee_moves_no_money", d.amount == 0, f"New payee {name}: no money moves" if d.amount == 0
        else f"Adding a payee in draft also moves money ({show_amount(d.amount)}).")
    ok = bool(name) and _said(low, [name])
    add("new_payee_name_grounded", ok, f"New payee {name}: name was said by you" if ok
        else f"New payee name in draft ({name}) wasn't said by you.")
    taken = {a.lower() for p in bank.payees for a in p.aliases + [p.display_name]}
    ok = name.lower() not in taken
    add("new_payee_is_new", ok, f"New payee {name}: no saved payee has this name" if ok
        else f"You already have a saved payee called {name}.")
    m = method_of(np)
    if m == "paynow":
        ok = np.get("proxy", "") in extract_proxies(text)
        add("new_payee_account_grounded", ok, f"New payee {name}: PayNow ID was said by you" if ok
            else f"PayNow ID for the new payee ({d.payee_account_masked}) wasn't said by you.")
    elif m == "bill":
        b = bank.billers.get(np.get("biller_id", ""), {})
        ok = bool(b) and _said(low, [b.get("name", "")] + list(b.get("aliases", [])))
        add("new_payee_biller_grounded", ok, f"New payee {name}: biller was chosen by you" if ok
            else f"Biller for the new payee ({b.get('name', np.get('biller_id'))}) wasn't chosen by you.")
        ok = bool(np.get("ref")) and np["ref"].lower() in text.lower()
        add("new_payee_account_grounded", ok, f"New payee {name}: bill reference was said or typed by you" if ok
            else f"Bill reference for the new payee ({d.payee_account_masked}) wasn't said by you.")
    else:
        if m == "card":
            digits = card_digits(np.get("card_number"))
            ok = bool(digits) and digits in {card_digits(x) for x in re.findall(r"\d(?:[ -]?\d){12,18}", text)}
            what = "card number"
        else:
            ok = account_digits(np.get("account")) in find_accounts(blank_proxies(text))
            what = "account number"
        add("new_payee_account_grounded", ok, f"New payee {name}: {what} was said by you" if ok
            else f"The {what} for the new payee ({d.payee_account_masked}) wasn't said by you.")
        said_banks = {bank_in(w) for w in text.split("\n")} | {bank_in(text)}
        ok = np.get("bank") in said_banks or _said(low, [np.get("bank", "")])
        add("new_payee_bank_grounded", ok, f"New payee {name}: bank was named by you" if ok
            else f"Bank for the new payee ({np.get('bank')}) wasn't named by you.")


def _check_one_time(d: TransactionDraft, tag: str, text: str, low: str, add) -> None:
    """F3: a payment to someone who isn't a saved payee (PayNow number or bank account typed or said by the customer).
    The name, the number and (for an account) the bank must all come from the customer's words; a value changed in the
    edit form (`recipient` in `d.edited`) is grounded by the edit instead."""
    rec = d.recipient or {}
    edited = "recipient" in d.edited
    nameless = d.action == "account_transfer" and d.payee_display == d.payee_account_masked      # shown as the account itself
    ok = nameless or bool(d.payee_display) and _said(low, [d.payee_display])
    add("one_time_name_grounded", ok, f"{tag}: no name was given" if nameless else f"{tag}: the name was said by the customer" if ok
        else f"The name in draft ({d.payee_display}) wasn't said by you.")
    if d.action == "paynow":
        return                                           # the PayNow checks below cover the number
    digits = account_digits(rec.get("account"))
    problem = account_problem(digits) or (None if rec.get("bank") in BANKS else f"unknown bank {rec.get('bank')!r}")
    add("account_format", problem is None, f"{tag}: bank account number is well formed" if problem is None
        else f"Account number in draft isn't valid: {problem}")
    id_ok = d.payee_id == account_payee_id(rec.get("bank", ""), digits)
    add("account_id_matches", id_ok, f"{tag}: recipient id matches the account number" if id_ok
        else "The recipient id in draft doesn't match its account number.")
    if edited:
        add("payee_grounded", True, f"{tag}: account number typed by you in the edit form (source: edit)", "edit")
        add("bank_grounded", True, f"{tag}: bank chosen by you in the edit form (source: edit)", "edit")
        return
    ok = digits in find_accounts(blank_proxies(text))
    add("payee_grounded", ok, f"{tag}: account number was said or typed by the customer" if ok
        else f"Account number in draft ({d.payee_account_masked}) wasn't said by you.")
    said_banks = {bank_in(w) for w in text.split("\n")} | {bank_in(text)}
    ok = rec.get("bank") in said_banks
    add("bank_grounded", ok, f"{tag}: bank was named by the customer" if ok
        else f"Bank in draft ({rec.get('bank')}) wasn't named by you.")


def _check_balances(drafts: list[TransactionDraft], bank: BankView, add) -> None:
    """`within_balance`: payment by payment, in order (docs/11). Each payment leaves its source account, and a transfer
    between own accounts reaches the other one, so a later payment may use money an earlier one moved in. Stops at the
    first payment that does not fit. "Balance" in the text = starting balance plus what earlier payments moved in."""
    out, into = defaultdict(int), defaultdict(int)
    for d in drafts:
        if d.action == "add_payee":
            continue
        src, cents = d.source_account_id, to_cents(d.amount)
        out[src] += cents
        have = bank.balances_cents.get(src, 0) + into[src]
        if out[src] > have:
            add("within_balance", False, f"Total from {bank.account_by_id(src).name} ({display(out[src])}) is more than its "
                                         f"balance ({display(have)}).")
            return
        if d.action == "own_transfer":
            into[d.payee_id] += cents
    for acc_id, total in out.items():
        have = bank.balances_cents.get(acc_id, 0) + into[acc_id]
        add("within_balance", True, f"{bank.account_by_id(acc_id).name}: total {display(total)} vs balance {display(have)}")


def short_of_money(drafts: list[TransactionDraft], bank: BankView) -> TransactionDraft | None:
    """The first payment its account can't cover, counted as `within_balance` counts."""
    for i, d in enumerate(drafts, 1):
        fits: list[bool] = []
        _check_balances(drafts[:i], bank, lambda name, ok, detail: fits.append(ok))
        if not all(fits):
            return d
    return None


def _pair_payments(user_words: list[str], drafts: list[TransactionDraft], bank: BankView) -> list[tuple[bool, str]]:
    """Each amount must sit closer to its own payee than to another draft's payee.

    Distance is (clauses apart, characters apart), so "50 to John Tan and 500 to Mum" pairs 50 with John Tan.
    Runs per segment (transcript, each answer) and only where 2+ drafts' amounts appear together.
    A name inside a longer name of a different payee ("john" in "john lim") does not count for the shorter one.
    """
    results: list[tuple[bool, str]] = []
    for segment in user_words:
        amounts = extract_amount_spans(segment)
        here = [d for d in drafts if any(abs(v - d.amount) < 0.005 for v, _, _, _ in amounts)]
        if len(here) < 2:
            continue
        breaks = [m.start() for m in _CLAUSE_BREAK.finditer(segment.lower())]
        clause = lambda pos: sum(1 for b in breaks if b < pos)  # noqa: E731
        raw = {d.draft_id: _name_spans(segment, d, bank) for d in drafts}
        names: dict[str, list[tuple[int, int]]] = {}
        for d in drafts:
            others = [sp for o in drafts if o.payee_id != d.payee_id for sp in raw[o.draft_id]]
            names[d.draft_id] = [(a, b) for a, b in raw[d.draft_id]
                                 if not any(oa <= a and b <= ob and (ob - oa) > (b - a) for oa, ob in others)]

        def dist(span: tuple[int, int], name: tuple[int, int]) -> tuple[int, int]:
            return abs(clause(span[0]) - clause(name[0])), max(0, name[0] - span[1], span[0] - name[1])

        for d in here:
            own = names[d.draft_id]
            if not own:
                continue                      # payee named in another segment: nothing to compare here
            others = [(o, sp) for o in drafts if o.payee_id != d.payee_id for sp in names[o.draft_id]]
            spans = [(a, b) for v, _, a, b in amounts if abs(v - d.amount) < 0.005]
            best_other = None
            ok = False
            for sp in spans:
                mine = min(dist(sp, n) for n in own)
                theirs = min(((dist(sp, n), o) for o, n in others), default=None, key=lambda t: t[0])
                if theirs is None or mine <= theirs[0]:
                    ok = True
                    break
                best_other = best_other or theirs[1]
            amt = show_amount(d.amount)
            if ok:
                results.append((True, f"{d.payee_display}: amount {amt} is next to this payee in what you said"))
            else:
                results.append((False, f"Amount {amt} is next to {best_other.payee_display} in what you said, not {d.payee_display}."))
    return results


def validate(user_words: list[str], drafts: list[TransactionDraft], bank: BankView,
             proof_checks: list[Check] | None = None) -> ValidationReport:
    """`bank` is the customer's read-only data; its balances are what `within_balance` checks against.
    `proof_checks` (live mode, from proof.check): they replace the word checks, no_extra_drafts and pairing, which need `user_words`.
    KYC, action, rail, currency, format and balance are checked the same way in both modes."""
    if proof_checks is not None:
        user_words = []
    real_bank, bank = bank, bank.with_new_payees(drafts)         # F4: a payment may be to a payee this payload saves
    text = "\n".join(user_words)
    low = " " + re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", text.lower())) + " "
    stated = Counter(round(v, 2) for v, _ in extract_amounts(text))
    proxies = set(extract_proxies(text))
    checks: list[Check] = []
    def add(name, ok, detail, source="words"):
        if proof_checks is not None and name in WORD_CHECKS:
            return
        checks.append(Check(name=name, passed=bool(ok), detail=detail, source=source))

    kyc = bank.customer["kyc_status"]
    add("kyc", kyc == "Verified", f"Customer KYC status is {kyc}")
    add("has_drafts", drafts, f"{len(drafts)} draft(s) to audit" if drafts else "There is no payment draft to check.")

    used = Counter()
    for d in drafts:
        if d.action == "add_payee":
            _check_new_payee(d, text, low, real_bank, add)
            rail_ok = d.rail in EXPECTED_RAIL[d.action]
            add("rail_matches_action", rail_ok, f"New payee {d.payee_display}: {d.rail}" if rail_ok
                else f"Rail in draft ({d.rail}) doesn't fit adding a payee.")
            continue
        tag = f"{d.payee_display}, {display(to_cents(d.amount), d.currency)}"
        amt = show_amount(d.amount)
        if d.payee_id.startswith("P-N-") and not any(p.payee_id == d.payee_id for p in real_bank.payees):
            earlier = any(x.action == "add_payee" and x.payee_id == d.payee_id for x in drafts[:drafts.index(d)])
            add("pay_to_new_payee_has_add", earlier, f"{tag}: the payee is saved by an earlier step in this payload" if earlier
                else f"Payment to {d.payee_display} comes before (or without) the step that saves them.")
        # F2: a field in `d.edited` was typed by the customer in the fixed edit form (set only by editing.apply_edit,
        # never by the parser), so that field is grounded by the edit. Every other field keeps its grounding in the words.
        amount_edited = "amount" in d.edited
        n = stated[round(d.amount, 2)] > 0
        if amount_edited:
            add("amount_grounded", True, f"{tag}: amount typed by you in the edit form (source: edit)", "edit")
        else:
            add("amount_grounded", n, f"{tag}: amount appears in the customer's words" if n
                else f"Amount in draft ({amt}) doesn't appear in what you said.")
            used[round(d.amount, 2)] += 1

        if d.action == "paynow":
            proxy = d.payee_id.removeprefix("PN-")
            if "recipient" in d.edited and d.one_time:     # F3: the number was typed in the edit form
                ok = proxy in bank.paynow and (d.recipient or {}).get("proxy") == proxy
                add("payee_grounded", ok, f"{tag}: PayNow number typed by you in the edit form (source: edit)" if ok
                    else f"PayNow number in draft ({d.payee_account_masked}) isn't a registered PayNow number.", "edit")
            else:
                ok = proxy in proxies and proxy in bank.paynow
                add("payee_grounded", ok, f"{tag}: PayNow ID was said by the customer" if ok
                    else f"PayNow number in draft ({d.payee_account_masked}) wasn't said by you.")
            problem = format_problem(proxy)
            add("proxy_format", problem is None, f"{tag}: PayNow ID is well formed" if problem is None
                else f"PayNow ID in draft ({d.payee_account_masked}) isn't valid: {problem}")
        elif d.action == "account_transfer":
            pass                                  # grounded by `_check_one_time` below
        elif d.action == "own_transfer":
            a = bank.account_by_id(d.payee_id)
            ok = _said(low, a.aliases + [a.name])
            add("payee_grounded", ok, f"{tag}: destination account is named in the customer's words" if ok
                else f"Destination account in draft ({a.name}) wasn't named in what you said.")
            differ = d.payee_id != d.source_account_id
            add("own_accounts_differ", differ, f"{tag}: from and to accounts differ" if differ
                else f"From and to accounts in draft are the same ({a.name}).")
        else:
            p = bank.payee_by_id(d.payee_id)
            ok = _said(low, p.aliases + [p.display_name])
            add("payee_grounded", ok, f"{tag}: payee is named in the customer's words" if ok
                else f"Payee in draft ({p.display_name}) wasn't named in what you said.")
            kind_ok = {"payee_transfer": "person", "bill_payment": "biller", "card_payment": "card"}[d.action] == p.kind
            add("action_matches_payee", kind_ok, f"{tag}: {d.action} to a saved {p.kind}" if kind_ok
                else f"Payment type in draft ({d.action}) doesn't fit {p.display_name}, a saved {p.kind}.")

        if d.one_time:
            _check_one_time(d, tag, text, low, add)
        rail_ok = d.rail in EXPECTED_RAIL[d.action]
        if d.action == "account_transfer":     # the same rail rule as a saved payee: VoicePay is Internal, other banks FAST
            rail_ok = rail_ok and (d.rail == "Internal") == ((d.recipient or {}).get("bank") == "VoicePay")
        if d.action == "payee_transfer":     # PayNow only for a payee saved by PayNow proxy, and then always PayNow
            rail_ok = rail_ok and (d.rail == "PayNow") == bool(bank.payee_by_id(d.payee_id).paynow_proxy)
        add("rail_matches_action", rail_ok, f"{tag}: {d.action} via {d.rail}" if rail_ok
            else f"Rail in draft ({d.rail}) doesn't fit a {d.action}.")

        if d.source_account_id != bank.default_source:
            src = bank.account_by_id(d.source_account_id)
            implicit = d.action == "own_transfer"  # "move 500 to my current" implies the other account
            if "source_account" in d.edited:     # picked in the edit form's list of the customer's own accounts
                add("source_grounded", True, f"{tag}: source account {src.name} chosen by you in the edit form (source: edit)",
                    "edit")
            else:
                ok = implicit or _said(low, src.aliases + [src.name])
                add("source_grounded", ok, f"{tag}: non-default source account {src.name} was chosen by the customer" if ok
                    else f"Source account in draft ({src.name}) wasn't chosen by you.")

        ok = d.currency == "SGD" or _said(low, CURRENCY_WORDS.get(d.currency, [d.currency]))
        add("currency_grounded", ok, f"{tag}: currency {d.currency}" if ok
            else f"Currency in draft ({d.currency}) wasn't said by you.")

    for amount, n in used.items():
        if not stated[amount]:
            continue                      # never said at all: amount_grounded already fails for it
        ok = n <= stated[amount]
        add("no_extra_drafts", ok, f"{display(to_cents(amount))} used by {n} draft(s), stated {stated[amount]} time(s)" if ok
            else f"Amount {show_amount(amount)} is used by {n} drafts but you said it {stated[amount]} time{'s' if stated[amount] != 1 else ''}.")

    _check_balances(drafts, bank, add)

    for ok, detail in _pairing(user_words, drafts, bank):
        add("pairing", ok, detail)
    checks += proof_checks or []

    return ValidationReport(passed=all(c.passed for c in checks), checks=checks)
