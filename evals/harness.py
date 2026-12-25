"""Shared eval helpers: a throwaway seeded DB, the drafting stages without a session, gold drafts, scoring.

Expected answers always come from the dataset; nothing here asks a model whether a draft is right.
"""
from __future__ import annotations

import json
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Iterator

from backend.bank.new_payee import account_payee_id
from backend.bank.queries import BankView
from backend.pipeline.offline import shield
from backend.pipeline.orchestrator import Orchestrator
from backend.pipeline.resolver import SAVE_NO, resolve
from backend.shared.db import dispose
from backend.shared.models import Clarification, ParsedIntent, TransactionDraft
from backend.shared.money import to_cents

from .cases import ExpectedDraft

FIELDS = ("action", "payee", "amount", "source", "reference")


def resolve_checked(intents: list[ParsedIntent], answers: dict[str, str], bank: BankView, typed=()):
    """resolve(), with the customer's tick under every "registered to X, not Y" warning (docs/10, 2026-12-24). The suites score what was
    drafted; that the warning comes first is tested in tests/test_paynow_directory.py."""
    answers = dict(answers)
    drafts, questions = resolve(intents, answers, bank, typed)
    warned = [q for q in questions if (q.card or {}).get("name_warning")]
    for q in warned:
        i = q.intent_index
        if q.kind == "save_card":
            values = q.card["values"]
            answers[f"c{i}-savecard"] = json.dumps({**values, "name_ok": values["proxy"]})
        else:
            answers[f"c{i}-nameok"] = q.prefill
    return resolve(intents, answers, bank, typed) if warned else (drafts, questions)


@contextmanager
def sandbox(parser, blind) -> Iterator[Orchestrator]:
    """An orchestrator on a fresh seeded DB in a temp folder (never touches data/backend.shared.db)."""
    with tempfile.TemporaryDirectory(prefix="dcta-evals-", ignore_cleanup_errors=True) as d:
        db = Path(d) / "evals.db"
        orc = Orchestrator(db_path=db, parser=parser, blind=blind)
        try:
            yield orc
        finally:
            dispose(db)            # Windows cannot delete a file with open connections


@dataclass
class DraftRun:
    """What the drafting stages produced for one utterance (no session, nothing written)."""
    kept: str
    ignored: list[dict] = field(default_factory=list)
    drafts: list[TransactionDraft] = field(default_factory=list)
    questions: list[Clarification] = field(default_factory=list)
    error: str | None = None


def draft(parser, say: str, bank: BankView, answers: dict[str, str] | None = None) -> DraftRun:
    """shield -> parser -> resolver, as the orchestrator runs them. `answers` = click answers (F3 number card, bank and
    save choice go to the resolver directly, so they need no parser round)."""
    kept, ignored = shield.drop_suspicious(say)
    run = DraftRun(kept=kept, ignored=ignored)
    if not kept:
        return run
    try:
        parsed = parser.parse(kept, bank)
        run.drafts, run.questions = resolve_checked(parsed.intents, dict(answers or {}), bank)
    except Exception as e:  # a failing case, not a crashed run
        run.error = f"{type(e).__name__}: {e}"
    return run


# ---------- field comparison ----------

def cents(amount: float | str | Decimal) -> int:
    return to_cents(Decimal(str(amount)).quantize(Decimal("0.01")))


def expected_source(e: ExpectedDraft, bank: BankView) -> str:
    if e.source:
        return e.source
    if e.action == "own_transfer" and e.payee == bank.default_source:
        return next(a.account_id for a in bank.accounts if a.account_id != bank.default_source)
    return bank.default_source


def expected_fields(e: ExpectedDraft, bank: BankView) -> dict:
    if e.action == "add_payee":          # the "payee" field holds name | bank (or biller) | account, proxy, card number or ref
        payee = (f"{e.payee}|{e.biller}|{e.ref}" if e.biller else
                 f"{e.payee}|{'PayNow' if e.proxy else e.bank}|{e.proxy or e.card_number or e.account}")
        return {"action": e.action, "payee": payee, "amount": 0, "source": bank.default_source, "reference": None}
    payee = account_payee_id(e.bank, e.account) if e.action == "account_transfer" else e.payee
    return {"action": e.action, "payee": f"{payee}|{e.name}" if e.name else payee, "amount": cents(e.amount),
            "source": expected_source(e, bank), "reference": e.reference}


def actual_fields(d: TransactionDraft, new_ids: frozenset = frozenset()) -> dict:
    if d.action == "add_payee":
        np = d.new_payee or {}
        payee = (f"{np.get('name')}|{np.get('biller_id')}|{np.get('ref')}" if np.get("method") == "bill" else
                 f"{np.get('name')}|{np.get('bank')}|{np.get('proxy') or np.get('card_number') or np.get('account')}")
        return {"action": d.action, "payee": payee, "amount": cents(d.amount), "source": d.source_account_id,
                "reference": d.reference}
    payee = "new" if d.payee_id in new_ids else d.payee_id.removeprefix("PN-")        # F4: paid to a payee saved just before
    return {"action": d.action, "payee": f"{payee}|{d.payee_display}" if d.one_time else payee, "amount": cents(d.amount),
            "source": d.source_account_id, "reference": d.reference}


@dataclass
class Score:
    right: int
    total: int
    diffs: list[str]

    @property
    def passed(self) -> bool:
        return self.right == self.total and not self.diffs


def score_drafts(expect: list[ExpectedDraft], run: DraftRun, bank: BankView) -> Score:
    """Order-sensitive, field by field. A question, an error, a missing or an extra draft scores every
    field of that payment wrong (decision log, M6)."""
    total = len(FIELDS) * max(len(expect), len(run.drafts))
    if run.error:
        return Score(0, total, [f"error: {run.error}"])
    if not run.kept:
        return Score(0, total, ["everything was ignored by the shield"])
    if run.questions:
        return Score(0, total, [f"asked ({q.field}): {q.question}" for q in run.questions])
    right, diffs = 0, []
    new_ids = frozenset(d.payee_id for d in run.drafts if d.action == "add_payee")
    for i in range(max(len(expect), len(run.drafts))):
        if i >= len(run.drafts):
            diffs.append(f"#{i + 1}: missing draft {expected_fields(expect[i], bank)}")
            continue
        if i >= len(expect):
            diffs.append(f"#{i + 1}: extra draft {actual_fields(run.drafts[i], new_ids)}")
            continue
        want, got = expected_fields(expect[i], bank), actual_fields(run.drafts[i], new_ids)
        for f in FIELDS:
            if want[f] == got[f]:
                right += 1
            else:
                diffs.append(f"#{i + 1} {f}: expected {want[f]!r}, got {got[f]!r}")
    return Score(right, total, diffs)


# ---------- gold drafts (built from the expectation, never from the parser) ----------

def gold_drafts(expect: list[ExpectedDraft], bank: BankView) -> list[TransactionDraft]:
    """The correct drafts for a case, built by the deterministic resolver from the expected ids.
    The amount question is marked as answered so a plausibility question cannot stop it."""
    intents = []
    answers: dict[str, str] = {}
    if any(e.payee == "new" for e in expect):          # F4: save + pay, answered through the number card and the Save payee card
        add = next(e for e in expect if e.action == "add_payee")
        pay = next(e for e in expect if e.payee == "new")
        number = add.proxy or add.account or "91234567"
        card = {"name": add.payee}
        if add.biller:
            card.update(method="bill", biller_id=add.biller, ref=add.ref)
        elif add.card_number:
            card.update(method="card", bank=add.bank, card_number=add.card_number)
        elif add.proxy:
            card.update(method="paynow", proxy=add.proxy, proxy_kind="mobile" if add.proxy.isdigit() else "nric")
        else:
            card.update(method="bank", bank=add.bank, account=add.account)
        answers = {"c0-number": number, "c0-save": f"Yes, save {add.payee}", "c0-savecard": json.dumps(card)}
        if add.bank and not add.proxy:
            answers["c0-bank"] = add.bank
        intents = [ParsedIntent(action="payee_transfer", payee_name=add.payee, payee_ref=None, amount=float(Decimal(str(pay.amount))),
                                amount_text="", from_account_ref=expected_source(pay, bank), reference=pay.reference)]
        drafts, questions = resolve_checked(intents, answers, bank, {"c0-amount"})
        if questions:
            raise ValueError(f"expectation does not resolve: {[q.question for q in questions]}")
        return drafts
    for e in expect:
        if e.action == "account_transfer":      # F3: the one-time path, answered No at the Save question
            i = len(intents)
            intents.append(ParsedIntent(action="payee_transfer", payee_name=e.name, payee_ref=None, amount=float(Decimal(str(e.amount))),
                                        amount_text="", new_payee_account=e.account, new_payee_bank=e.bank,
                                        from_account_ref=expected_source(e, bank), reference=e.reference))
            answers[f"c{i}-save"] = SAVE_NO
            continue
        if e.action == "add_payee":
            intents.append(ParsedIntent(action="add_payee", payee_name=e.payee, amount=None, amount_text="",
                                        new_payee_bank=e.bank, new_payee_account=e.account, paynow_proxy=e.proxy))
            continue
        paynow = e.action == "paynow"
        intents.append(ParsedIntent(action=e.action, payee_name="" if paynow else e.payee,
                                    payee_ref=None if paynow else e.payee, paynow_proxy=e.payee if paynow else None,
                                    from_account=None, from_account_ref=expected_source(e, bank),
                                    amount=float(Decimal(str(e.amount))), amount_text="", reference=e.reference))
    drafts, questions = resolve_checked(intents, answers, bank, {f"c{i}-amount" for i in range(len(intents))})
    if questions:
        raise ValueError(f"expectation does not resolve: {[q.question for q in questions]}")
    return drafts
