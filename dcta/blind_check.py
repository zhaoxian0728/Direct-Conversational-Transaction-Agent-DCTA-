"""Blind check: the second half of the Validation Agent (docs/03).

A separate model (`claude-haiku-5-5`, effort low, no tools) re-reads **only the customer's words** and lists
the payments it hears. Code then compares that list with the drafts. It shares no code or prompt with the
parser, never sees the parser's output, and never passes by default: any error or timeout freezes.

`OfflineBlindChecker` is a deterministic stand-in used whenever there is no API key (decision log); it is
labelled "offline" in the inspector and freezes only on a real mismatch.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, Optional, Sequence

import anthropic
import pydantic
from pydantic import BaseModel, Field

from . import config
from .bank import BankView
from .models import TransactionDraft
from .money import to_cents
from .newpayee import ACCOUNT_RE, account_digits, bank_in, card_values_from_words, find_accounts, method_of
from .paynow import mask_card
from .numbers import blank_proxies, extract_amount_spans, extract_proxies, normalise_proxy, show_amount

FAIL_MESSAGE = "I couldn't double-check this; please try again."


# ---------- structured output ----------

class BlindItem(BaseModel):
    payee_words: str = Field(description="The customer's words for who or what receives the money")
    amount: Optional[str] = Field(description="Amount as a decimal string with 2 decimals, e.g. '50.00'; null if none was given")
    # Open (docs/10): not in docs/03's schema; holds what the customer said so the freeze message can quote it.
    amount_words: str = Field(description="The exact words the customer used for the amount; empty if none")
    source_words: Optional[str] = Field(description="The customer's words for the account to pay from, or null if none was named")
    kind: Literal["payment", "add_payee"] = Field(default="payment", description=(
        "payment = money to send; add_payee = the customer asked to save a new payee (no money moves, amount null)"))
    account_words: Optional[str] = Field(default=None, description=(
        "the account number or PayNow number/ID the customer gave for the new payee (add_payee) or for a person paid by number (payment), as said; else null"))


class BlindResult(BaseModel):
    items: list[BlindItem] = Field(description="One item per payment the customer asked for, in order")


class BlindUnavailable(RuntimeError):
    """The live check failed (timeout, connection, HTTP error, refusal, no valid output). Always freezes."""

    def __init__(self, message: str, calls: list[dict] | None = None):
        super().__init__(message)
        self.calls = calls or []


@dataclass
class BlindRun:
    result: BlindResult
    calls: list[dict] = field(default_factory=list)


# ---------- live check ----------

_TAG = re.compile(r"</?\s*(?:transcript|answer)\s*>", re.I)


def _as_data(text: str) -> str:
    return _TAG.sub(" ", text)


def build_message(transcript: str, answers: Sequence[str] = ()) -> str:
    parts = [f"<transcript>\n{_as_data(transcript)}\n</transcript>"]
    parts += [f"<answer>\n{_as_data(a)}\n</answer>" for a in answers]
    return "\n".join(parts)


def load_prompt(version: str = config.BLIND_PROMPT_VERSION) -> str:
    return (config.PROMPTS_DIR / f"{version}.md").read_text(encoding="utf-8")


class ClaudeBlindChecker:
    mode = "live"

    def __init__(self, client: Any = None, model: str = config.BLIND_MODEL):
        if client is None:
            # No SDK retries: the whole check has 8 s, and a failure freezes anyway.
            client = anthropic.Anthropic(timeout=config.BLIND_TIMEOUT_S, max_retries=0)
        self.client = client
        self.model = model
        self.prompt_version = config.BLIND_PROMPT_VERSION
        self.system = [{"type": "text", "text": load_prompt(self.prompt_version), "cache_control": {"type": "ephemeral"}}]

    def check(self, transcript: str, answers: Sequence[str] = ()) -> BlindRun:
        started = time.perf_counter()
        transcript, answers = mask_card(transcript), [mask_card(a) for a in answers]   # F4: no card number leaves the backend
        try:
            response = self.client.messages.parse(
                model=self.model,
                max_tokens=config.BLIND_MAX_TOKENS,
                system=self.system,
                messages=[{"role": "user", "content": build_message(transcript, answers)}],
                output_format=BlindResult,
                output_config={"effort": config.BLIND_EFFORT},
                timeout=config.BLIND_TIMEOUT_S,
            )
        except (anthropic.APITimeoutError, anthropic.APIConnectionError) as e:
            raise BlindUnavailable(type(e).__name__) from e
        except anthropic.APIStatusError as e:
            raise BlindUnavailable(f"HTTP {e.status_code}") from e
        except (pydantic.ValidationError, ValueError) as e:
            raise BlindUnavailable(f"invalid structured output: {type(e).__name__}") from e
        calls = [self._record(response, time.perf_counter() - started)]
        if response.stop_reason == "refusal":       # Haiku 5.5 has no server-side fallback
            raise BlindUnavailable("declined", calls)
        parsed = getattr(response, "parsed_output", None)
        if response.stop_reason == "max_tokens" or not isinstance(parsed, BlindResult):
            raise BlindUnavailable(f"no parsed output (stop_reason={response.stop_reason})", calls)
        return BlindRun(parsed, calls)

    def _record(self, response: Any, seconds: float) -> dict:
        usage = getattr(response, "usage", None)
        return {"model": getattr(response, "model", self.model), "purpose": "blind",
                "prompt_version": self.prompt_version, "stop_reason": response.stop_reason,
                "input_tokens": getattr(usage, "input_tokens", None), "output_tokens": getattr(usage, "output_tokens", None),
                "cache_read_tokens": getattr(usage, "cache_read_input_tokens", None), "ms": round(seconds * 1000)}


# ---------- offline stand-in ----------

# Own clause splitter (shares nothing with the parser). "and" splits unless a number word follows
# ("one hundred and fifty" stays whole).
_NUM_WORD = r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|" \
            r"seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|a)"
_SPLIT = re.compile(rf",(?!\d)|;|\.(?!\w)|\bthen\b|\balso\b|\band\b(?!\s+{_NUM_WORD}\b)", re.I)
_VERB = re.compile(r"\b(pay|send|transfer|move|give|top up|paynow|settle)\b", re.I)
_FROM = re.compile(r"\bfrom\s+(.+?)(?=\s+to\b|$)", re.I)
_CODES = re.compile(r"\b(?:ref(?:erence)?|bill (?:no|number)|account (?:no|number))\.?\s*(?:no\.?|number)?\s*[A-Z0-9-]{3,}"
                    r"|\b[A-Z0-9]+(?:-[A-Z0-9]+)+\b", re.I)                    # bill refs like 1-77420 are not amounts
_PARENS = re.compile(r"\([^)]*\)")                                             # masked accounts in button labels
_FILLER = {"pay", "send", "transfer", "move", "give", "top", "up", "paynow", "settle", "to", "of", "please", "the",
           "dollars", "dollar", "sgd", "s", "bucks"}
_ADD = re.compile(r"^\s*(?:please\s+)?(?:add|save)\b", re.I)
_PAYEE_WORD = re.compile(r"\bpayees?\b", re.I)
_ADD_FILLER = _FILLER | {"add", "save", "as", "a", "an", "new", "payee", "payees", "called", "named", "account", "number",
                         "no", "with", "at", "by", "my", "list", "bank", "for", "under", "and"}
SAVE_YES_PREFIX = "Yes, save "       # F3: "Save <Name> for next time?" (same text as the resolver's; kept separate)
SAVE_NO = "No, just this once"
DROP_OPTION = "Drop this payment"
ADD_OPTION = "Add as new payee"      # same text as the resolver's option (kept separate: no shared code path)


def _words(text: str) -> str:
    toks = re.findall(r"[a-z0-9]+", text.lower())
    return " ".join(t for t in toks if t not in _FILLER)


def _account_spans(text: str) -> list[tuple[int, int]]:
    """Bank account numbers (8 to 14 digits) outside PayNow numbers: they are not amounts."""
    return [m.span() for m in ACCOUNT_RE.finditer(blank_proxies(text))]


def _without(text: str, spans: list[tuple[int, int]]) -> str:
    for a, b in sorted(spans, reverse=True):
        text = text[:a] + " " * (b - a) + text[b:]
    return text


class OfflineBlindChecker:
    """Deterministic stand-in: one item per amount said, payee words = the rest of its clause.

    Answers are folded in (open, docs/10): an amount fills the only item without one, else replaces the amount of the
    only item, else becomes an extra item (fail closed). Other answer words are added to every item's payee
    words (that only widens the payee match; the amount must still match). "Drop this payment" adds nothing.
    """
    mode = "offline"

    def check(self, transcript: str, answers: Sequence[str] = ()) -> BlindRun:
        items: list[BlindItem] = []
        clauses = [c or "" for c in _SPLIT.split(transcript)]
        k = 0
        while k < len(clauses):
            clause = clauses[k]
            k += 1
            if _ADD.search(clause) and any(_PAYEE_WORD.search(c) for c in clauses[k - 1:k + 2]):
                # "add Alice Wong, Harbour Bank 123-456-7890, as a new payee": up to the next clause with a verb
                while k < len(clauses) and not (_VERB.search(clauses[k]) and not _ADD.search(clauses[k])):
                    clause, k = f"{clause} {clauses[k]}", k + 1
                items.append(self._add_item(clause))
                continue
            tail = _words(_CODES.sub(" ", clause))
            if items and tail and not _VERB.search(clause) and not extract_amount_spans(clause):
                # "Move a grant. To my savings": ASR punctuation cut the payee off its payment. Open (docs/10): the words
                # only widen the payee match of the payment before them (the amount must still match).
                items[-1] = items[-1].model_copy(update={"payee_words": f"{items[-1].payee_words} {tail}".strip()})
                continue
            for it in self._clause_items(clause):
                if items and items[-1].amount is None and it.amount is not None and not it.payee_words:
                    # "pay my Singtel bill, 65 dollars": a bare amount finishes the clause before it
                    items[-1] = items[-1].model_copy(update={"amount": it.amount, "amount_words": it.amount_words})
                else:
                    items.append(it)
        for answer in answers:
            items = self._fold(items, answer)
        return BlindRun(BlindResult(items=items))

    @staticmethod
    def _clause_items(clause: str) -> list[BlindItem]:
        clean = _CODES.sub(lambda m: " " * len(m.group(0)), clause)
        frm = _FROM.search(clean)
        source = _words(frm.group(1)) if frm else None
        body = _without(clean, [frm.span()]) if frm else clean
        accounts = [re.sub(r"\D", "", body[a:b]) for a, b in _account_spans(body)]   # F3: typed account numbers
        body = _without(body, _account_spans(body))
        amounts = extract_amount_spans(body)
        payee = _words(_without(body, [(a, b) for _, _, a, b in amounts]))
        if accounts:
            payee = f"{payee} {' '.join(accounts)}".strip()
        proxies = extract_proxies(body)          # kept as said: "alice.wong@vpay" must not become "alice wong vpay"
        if proxies:
            payee = f"{payee} {' '.join(proxies)}".strip()
        if amounts:
            return [BlindItem(payee_words=payee, amount=f"{Decimal(str(v)):.2f}", amount_words=w, source_words=source or None)
                    for v, w, _, _ in amounts]
        if _VERB.search(clause) and payee:
            return [BlindItem(payee_words=payee, amount=None, amount_words="", source_words=source or None)]
        return []

    @staticmethod
    def _add_item(clause: str) -> BlindItem:
        proxies = extract_proxies(clause)
        accounts = [] if proxies else find_accounts(blank_proxies(clause))
        rest = re.sub(r"[\d-]{6,}", " ", blank_proxies(clause))
        name = " ".join(t for t in re.findall(r"[a-z]+", rest.lower()) if t not in _ADD_FILLER)
        return BlindItem(payee_words=name, amount=None, amount_words="", source_words=None, kind="add_payee",
                         account_words=" ".join(proxies + accounts) or None)

    @staticmethod
    def _fold(items: list[BlindItem], answer: str) -> list[BlindItem]:
        if answer.strip() == DROP_OPTION:
            return items
        if answer.strip() == ADD_OPTION:
            # Open (docs/10): the payment the question was about becomes "add a payee". With one payment that is
            # clear; with several, the stand-in can't tell which, so it adds an empty item (freezes: fail closed).
            pays = [i for i, it in enumerate(items) if it.kind == "payment"]
            out = list(items)
            if len(pays) == 1:
                out[pays[0]] = out[pays[0]].model_copy(update={"kind": "add_payee", "amount": None, "amount_words": ""})
            else:
                out.append(BlindItem(payee_words="", amount=None, amount_words="", source_words=None, kind="add_payee"))
            return out
        if answer.strip() == SAVE_NO:
            return items                      # "pay once" adds no words
        if answer.strip().startswith(SAVE_YES_PREFIX):
            return items                      # F4: the payment stays; the Save payee card answer adds the "add payee" item
        if (card := card_values_from_words(answer.strip())) is not None:
            # F4: the Save payee card. It fills an add item that has no details yet (explicit "add X as a payee"), else it
            # is the extra "add payee" item that goes with the payment.
            name, rest = card
            # the customer may have renamed the payee on the card: the name only widens the payment's payee words
            out = [it.model_copy(update={"payee_words": f"{it.payee_words} {name}".strip()}) if it.kind == "payment" else it
                   for it in items]
            bare = [i for i, it in enumerate(out) if it.kind == "add_payee" and not it.account_words]
            adds = [i for i, it in enumerate(out) if it.kind == "add_payee"]
            if len(bare) == 1:
                out[bare[0]] = out[bare[0]].model_copy(update={"account_words": rest, "payee_words": name})
            elif adds:                        # the card was edited: its newest answer replaces the earlier one
                out[adds[-1]] = out[adds[-1]].model_copy(update={"account_words": rest, "payee_words": name})
            else:
                out.append(BlindItem(payee_words=name, amount=None, amount_words="", source_words=None, kind="add_payee",
                                     account_words=rest))
            return out
        adds = [i for i, it in enumerate(items) if it.kind == "add_payee" and not it.account_words]
        proxies = extract_proxies(answer)
        accounts = [] if proxies else find_accounts(blank_proxies(answer))
        if len(adds) == 1 and (proxies or accounts):
            # the details of the new payee, not an amount
            out = list(items)
            out[adds[0]] = out[adds[0]].model_copy(update={"account_words": " ".join(proxies + accounts)})
            return out
        text = _CODES.sub(lambda m: " " * len(m.group(0)), _PARENS.sub(" ", answer))
        accts = [re.sub(r"\D", "", text[a:b]) for a, b in _account_spans(text)]       # a typed account number is not an amount
        text = _without(text, _account_spans(text))
        amounts = extract_amount_spans(text)
        extra = _words(_without(text, [(a, b) for _, _, a, b in amounts]))
        if proxies:
            extra = f"{extra} {' '.join(proxies)}".strip()
        if accts:
            extra = f"{extra} {' '.join(accts)}".strip()
        out = list(items)
        if amounts:
            v, w, _, _ = amounts[0]
            new = {"amount": f"{Decimal(str(v)):.2f}", "amount_words": w}
            empty = [i for i, it in enumerate(out) if it.amount is None]
            if len(empty) == 1:
                out[empty[0]] = out[empty[0]].model_copy(update=new)
            elif len(out) == 1:
                out[0] = out[0].model_copy(update=new)
            else:
                out.append(BlindItem(payee_words=extra, amount=new["amount"], amount_words=w, source_words=None))
                return out
        if extra:
            out = [it.model_copy(update={"payee_words": f"{it.payee_words} {extra}".strip()}) for it in out]
        return out


def get_blind_checker():
    """Live Haiku only when the parser would use Claude too (decision log); otherwise the offline stand-in."""
    return ClaudeBlindChecker() if config.use_claude() else OfflineBlindChecker()


# ---------- comparison (code, shared by both checkers) ----------

def _norm(text: str) -> str:
    return " " + re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]", " ", (text or "").lower())).strip() + " "


def _names_in(words: str, names: list[str]) -> bool:
    low = _norm(words)
    return any(n.strip() and _norm(n) in low for n in names)


def _new_payee_ok(item: BlindItem, d: TransactionDraft, bank: BankView | None = None) -> bool:
    """add_payee: the customer asked to add a payee with this name and the details its method needs (PayNow ID, bank +
    account number, issuer + card number, or biller + reference), all in the words the blind reader heard."""
    np = d.new_payee or {}
    if item.kind != "add_payee" or not _names_in(item.payee_words, [np.get("name", "")]):
        return False
    said, m = item.account_words or "", method_of(np)
    if m == "paynow":
        return np.get("proxy", "") in extract_proxies(said) or normalise_proxy(said) == np.get("proxy")
    if m == "bill":
        b = ((bank.billers if bank else {}) or {}).get(np.get("biller_id", ""), {})
        return bool(b) and bool(np.get("ref")) and _names_in(said, [b.get("name", "")]) and np["ref"].lower() in said.lower()
    key = "card_number" if m == "card" else "account"
    digits = re.sub(r"\D", "", said)
    if m == "card" and (star := re.search(r"\*{4}(\d{4})", said)):    # the live reader only ever sees ****1111
        return bool(np.get(key)) and np[key][-4:] == star.group(1) and bank_in(said) == np.get("bank")
    return bool(np.get(key)) and re.sub(r"\D", "", np[key]) in digits and (m != "card" or bank_in(said) == np.get("bank"))


def _payee_ok(item: BlindItem, d: TransactionDraft, bank: BankView) -> bool:
    if d.action == "add_payee":
        return _new_payee_ok(item, d, bank)
    if item.kind != "payment":
        return False
    if d.action == "account_transfer":     # F3: the name, the account number and the bank, all from the customer
        said = f"{item.payee_words} {item.account_words or ''}"
        rec = d.recipient or {}
        return (_names_in(item.payee_words, [d.payee_display]) and bool(rec.get("account"))
                and account_digits(rec["account"]) in re.sub(r"\D", "", said) and bank_in(said) == rec.get("bank"))
    if d.action == "paynow":
        proxy = d.payee_id.removeprefix("PN-")
        digits = re.sub(r"\D", "", item.payee_words)
        said_proxy = proxy in extract_proxies(item.payee_words) or (proxy.isdigit() and proxy in digits) \
            or normalise_proxy(item.payee_words) == proxy
        return said_proxy and (not d.one_time or _names_in(item.payee_words, [d.payee_display]))
    if d.action == "own_transfer":
        a = bank.account_by_id(d.payee_id)
        return _names_in(item.payee_words, a.aliases + [a.name])
    p = bank.payee_by_id(d.payee_id)
    return _names_in(item.payee_words, p.aliases + [p.display_name])


def _cents(amount: str | None) -> int | None:
    if amount is None:
        return None
    try:
        return to_cents(Decimal(str(amount).replace(",", "").strip()).quantize(Decimal("0.01")))
    except (InvalidOperation, ValueError):
        return None


def _amount_ok(item: BlindItem, d: TransactionDraft) -> bool:
    if d.action == "add_payee":
        return item.amount is None or _cents(item.amount) == 0
    cents = _cents(item.amount)
    return cents is not None and cents == to_cents(d.amount)     # "differs by > 0.005" == different cents


def _source_ok(item: BlindItem, d: TransactionDraft, bank: BankView) -> bool:
    if not item.source_words or d.action == "add_payee":
        return True
    a = bank.account_by_id(d.source_account_id)
    return _names_in(item.source_words, a.aliases + [a.name])


def _said(item: BlindItem) -> str:
    return item.amount_words or (show_amount(float(Decimal(item.amount))) if _cents(item.amount) is not None else "no amount")


def compare(items: list[BlindItem], drafts: list[TransactionDraft], bank: BankView, dropped: int = 0) -> list[str]:
    """Reasons to freeze; empty means the blind list and the drafts agree.

    Every draft must match one blind item (payee, amount, source). Blind items left over are allowed only up to
    `dropped`, the payments the customer removed during clarification (owner decision, M3).
    """
    bank = bank.with_new_payees(drafts)          # F4: a payment may be to a payee this payload saves
    remaining = list(items)
    unmatched: list[TransactionDraft] = []
    for d in drafts:
        hit = next((it for it in remaining if _payee_ok(it, d, bank) and _amount_ok(it, d) and _source_ok(it, d, bank)), None)
        if hit is None:
            unmatched.append(d)
        else:
            remaining.remove(hit)

    reasons: list[str] = []
    count_off = False
    for d in unmatched:
        amt = show_amount(d.amount)
        if (it := next((i for i in remaining if _payee_ok(i, d, bank) and not _amount_ok(i, d)), None)):
            reasons.append(f"Amount in draft ({amt}) doesn't match what you said ({_said(it)}).")
        elif (it := next((i for i in remaining if _payee_ok(i, d, bank) and _amount_ok(i, d)), None)):
            src = bank.account_by_id(d.source_account_id).name
            reasons.append(f"Source account in draft ({src}) doesn't match what you said ({it.source_words}).")
        elif (it := next((i for i in remaining if _amount_ok(i, d)), None)):
            reasons.append(f"Payee in draft ({d.payee_display}) doesn't match who you named ({it.payee_words}).")
        elif len(items) != len(drafts):
            count_off = True              # explained by the count message below
            continue
        else:
            reasons.append(f"Payment in draft ({d.currency} {amt} to {d.payee_display}) isn't in what you said.")
            continue
        remaining.remove(it)
    if count_off or len(remaining) > dropped:
        reasons.append(f"I heard {len(items)} payment{'s' if len(items) != 1 else ''} but the draft has {len(drafts)}.")
    return reasons
