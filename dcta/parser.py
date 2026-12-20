"""Draft generators. The parser turns free text into `ParseResult` - it never executes anything.

- `ClaudeParser` runs a code-driven tool loop on the Messages API with structured output
  (used only when DCTA_PARSER selects it; tests mock the client).
- `RuleParser` is a deterministic fallback so the demo runs offline. It is deliberately
  simple; the Claude parser is the real one.

Both accept typed clarification answers as extra turns (`AnswerTurn`) and re-draft everything.
"""
from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Sequence
from typing import Any

import anthropic
import pydantic

from . import config
from .bank import BankView
from .lookup import TOOLS, list_my_accounts, lookup_paynow, run_tool, search_payees
from .models import AnswerTurn, ParsedIntent, ParseResult
from .newpayee import ACCOUNT_RE, BANKS, bank_in, clean_name, find_accounts, name_problem
from .numbers import NUMBER_WORDS, blank_proxies, extract_amount_spans, extract_amounts, extract_proxies

MAX_TOOL_ROUNDS = config.MAX_TOOL_ROUNDS


# ---------- errors (each maps to one customer message in the orchestrator) ----------

class ParserError(RuntimeError):
    """Base class. Anything not covered by a subclass is unexpected and freezes the session."""


class ParserRefused(ParserError):
    """The model (and its server-side fallback) declined the request."""


class ParserNoOutput(ParserError):
    """No valid ParseResult: missing or invalid output, max_tokens, or the round cap was used."""


class ParserUnavailable(ParserError):
    """Timeout, connection error, 429/5xx after SDK retries, or the whole-parse deadline passed."""


# ---------- prompt ----------

def load_prompt(version: str = config.PARSER_PROMPT_VERSION) -> str:
    return (config.PROMPTS_DIR / f"{version}.md").read_text(encoding="utf-8")


_TAG = re.compile(r"</?\s*(?:transcript|answer)\s*>", re.I)


def _as_data(text: str) -> str:
    """Customer words go inside tags; strip anything that could close or open our tags."""
    return _TAG.sub(" ", text)


def build_messages(transcript: str, turns: Sequence[AnswerTurn] = ()) -> list[dict]:
    """Transcript first, then each clarification as (assistant question, user answer)."""
    messages: list[dict] = [{"role": "user", "content": f"<transcript>\n{_as_data(transcript)}\n</transcript>"}]
    for t in turns:
        messages.append({"role": "assistant", "content": t.question})
        messages.append({"role": "user", "content": f"<answer>\n{_as_data(t.text)}\n</answer>"})
    return messages


def _cached_tools() -> list[dict]:
    """The 4 strict tools; cache_control on the last one caches the whole tool list."""
    tools = [dict(t) for t in TOOLS]
    tools[-1]["cache_control"] = {"type": "ephemeral"}
    return tools


# ---------- fallback-aware response handling ----------

# Block types from a declined model that must not be echoed (or run) when they precede the
# last `fallback` block. Docs: refusals-and-fallback, "Continuing the conversation".
_DROP_BEFORE_FALLBACK = {"thinking", "redacted_thinking", "connector_text", "tool_use"}


def _last_fallback_index(content: Sequence[Any]) -> int:
    idx = -1
    for i, block in enumerate(content):
        if getattr(block, "type", None) == "fallback":
            idx = i
    return idx


def echo_content(content: Sequence[Any]) -> list[Any]:
    """Assistant content to send back: unchanged (thinking blocks included), minus the
    declined model's thinking/tool calls before the last fallback block."""
    last = _last_fallback_index(content)
    return [b for i, b in enumerate(content) if not (i < last and getattr(b, "type", None) in _DROP_BEFORE_FALLBACK)]


def tool_calls(content: Sequence[Any]) -> list[Any]:
    """Only tool calls from the model that is serving the turn (after the last fallback block)."""
    last = _last_fallback_index(content)
    return [b for i, b in enumerate(content) if i > last and getattr(b, "type", None) == "tool_use"]


def _fell_back(response: Any) -> bool:
    if _last_fallback_index(getattr(response, "content", []) or []) >= 0:
        return True
    usage = getattr(response, "usage", None)
    return any(getattr(it, "type", None) == "fallback_message" for it in (getattr(usage, "iterations", None) or []))


# ---------- Claude parser ----------

class ClaudeParser:
    """Claude with read-only lookup tools, returning a schema-validated ParseResult.

    Request settings follow docs/03 and the SDK as installed (anthropic 2.x):
    `client.beta.messages.parse` (the beta namespace is where `fallbacks`/`betas` live), the
    Pydantic model passed as `output_format` (the SDK sends it as `output_config.format`, merged
    with `output_config.effort`), strict tools, `tool_choice` left at auto, no `thinking`
    (always on for Opus 5.5) and no sampling parameters.
    """

    name = "claude"

    def __init__(self, client: Any = None, model: str = config.PARSER_MODEL,
                 clock: Callable[[], float] = time.monotonic):
        if client is None:
            client = anthropic.Anthropic(timeout=config.PARSER_TIMEOUT_S, max_retries=config.PARSER_MAX_RETRIES)
        self.client = client
        self.model = model
        self.clock = clock
        self.prompt_version = config.PARSER_PROMPT_VERSION
        self.system = [{"type": "text", "text": load_prompt(self.prompt_version), "cache_control": {"type": "ephemeral"}}]
        self.tools = _cached_tools()
        self.last_trace: list[dict] = []
        self.last_calls: list[dict] = []

    def parse(self, transcript: str, bank: BankView, turns: Sequence[AnswerTurn] = ()) -> ParseResult:
        self.last_trace, self.last_calls = [], []
        messages = build_messages(transcript, turns)
        deadline = self.clock() + config.PARSER_DEADLINE_S
        for _ in range(MAX_TOOL_ROUNDS):
            remaining = deadline - self.clock()
            if remaining <= 0:
                raise ParserUnavailable(f"parser took longer than {config.PARSER_DEADLINE_S} s")
            response = self._call(messages, min(config.PARSER_TIMEOUT_S, remaining))
            if response.stop_reason == "refusal":
                details = getattr(response, "stop_details", None)
                raise ParserRefused(f"declined (category={getattr(details, 'category', None)})")
            if response.stop_reason != "tool_use":
                return self._read_output(response)
            calls = tool_calls(response.content)
            if not calls:
                raise ParserNoOutput("stop_reason was tool_use but no tool call came back")
            messages.append({"role": "assistant", "content": echo_content(response.content)})
            messages.append({"role": "user", "content": self._run_tools(calls, bank)})
        raise ParserNoOutput(f"no answer after {MAX_TOOL_ROUNDS} rounds")

    def _call(self, messages: list[dict], timeout: float) -> Any:
        started = time.perf_counter()
        try:
            response = self.client.beta.messages.parse(
                model=self.model,
                max_tokens=config.PARSER_MAX_TOKENS,
                system=self.system,
                tools=self.tools,
                messages=messages,
                output_format=ParseResult,
                output_config={"effort": config.PARSER_EFFORT},
                betas=[config.FALLBACK_BETA],
                fallbacks="default",
                timeout=timeout,
            )
        except (anthropic.APITimeoutError, anthropic.APIConnectionError) as e:
            raise ParserUnavailable(type(e).__name__) from e
        except anthropic.APIStatusError as e:
            if e.status_code == 429 or e.status_code >= 500:
                raise ParserUnavailable(f"HTTP {e.status_code}") from e
            raise ParserError(f"HTTP {e.status_code}") from e   # 4xx = our bug: freeze, don't retry
        except (pydantic.ValidationError, ValueError) as e:     # SDK validates parsed output on receipt
            raise ParserNoOutput(f"invalid structured output: {type(e).__name__}") from e
        self._record(response, time.perf_counter() - started)
        return response

    def _record(self, response: Any, seconds: float) -> None:
        usage = getattr(response, "usage", None)
        self.last_calls.append({
            "model": getattr(response, "model", self.model), "purpose": "parser",
            "prompt_version": self.prompt_version, "stop_reason": response.stop_reason,
            "input_tokens": getattr(usage, "input_tokens", None), "output_tokens": getattr(usage, "output_tokens", None),
            "cache_read_tokens": getattr(usage, "cache_read_input_tokens", None),
            "cache_creation_tokens": getattr(usage, "cache_creation_input_tokens", None),
            "ms": round(seconds * 1000), "fell_back": _fell_back(response),
        })

    def _run_tools(self, calls: list[Any], bank: BankView) -> list[dict]:
        """Run every requested tool; all results go back in one user message."""
        results = []
        for block in calls:
            args = block.input if isinstance(block.input, dict) else {}
            out = run_tool(block.name, args, bank)
            self.last_trace.append({"tool": block.name, "input": args, "output": out})
            result = {"type": "tool_result", "tool_use_id": block.id, "content": json.dumps(out)}
            if "error" in out:
                result["is_error"] = True
            results.append(result)
        return results

    @staticmethod
    def _read_output(response: Any) -> ParseResult:
        if response.stop_reason == "max_tokens":
            raise ParserNoOutput("output was cut off (max_tokens)")
        parsed = getattr(response, "parsed_output", None)
        if not isinstance(parsed, ParseResult):
            raise ParserNoOutput(f"no parsed output (stop_reason={response.stop_reason})")
        return parsed


# ---------- offline parser ----------

class RuleParser:
    """Offline fallback: split on conjunctions, then find one action, payee and amount per clause.
    Typed answers refine the intent and field they answer. Deliberately simple."""

    name = "rules"
    prompt_version = "rules"
    last_trace: list[dict] = []
    last_calls: list[dict] = []
    _SPLIT = re.compile(r"\s*(?:,(?!\d)|;|\.\s+|\band then\b|\bthen\b|\balso\b|\band\b(?=\s+(?:pay|send|transfer|move|give|paynow|top up)))\s*", re.I)
    _VERB = re.compile(r"\b(pay|send|transfer|move|give|top up|paynow|settle)\b", re.I)
    _REF = re.compile(r"\b(?:ref(?:erence)?|bill (?:no|number)|account (?:no|number))\.?\s*(?:no\.?|number)?\s*([A-Z0-9-]{3,})", re.I)
    _BARE_REF = re.compile(r"\b([A-Z0-9]+(?:-[A-Z0-9]+)+|\d{3,})\b", re.I)
    _FROM = re.compile(r"\bfrom\s+((?:my\s+)?[a-z]+(?:\s+account)?)", re.I)
    # "and" that may join two payments; not inside a spoken number ("one hundred and fifty", "and a half")
    _AND = re.compile(r"\band\b(?!\s+(?:" + "|".join(sorted(NUMBER_WORDS - {"and"}, key=len, reverse=True)) + r")\b)", re.I)
    # "add Alice Wong as a new payee", "save 9123 4567 as a payee called Mei"
    _ADD = re.compile(r"\b(?:add|save)\b(?=.*\bpayees?\b)", re.I)
    _ADD_FILLER = {"add", "save", "as", "a", "an", "new", "payee", "payees", "called", "named", "account", "acct",
                   "number", "no", "with", "at", "by", "paynow", "pay", "now", "my", "to", "list", "please", "bank",
                   "the", "for", "under", "vpa", "nric", "fin", "uen", "mobile", "and", "is", "their", "his", "her",
                   "of", "in", "on", "s"}
    # words that are not a payee's name in "send <name> 50" / "send 50 to <name>"
    _NAME_FILLER = {"pay", "send", "transfer", "move", "give", "top", "up", "settle", "to", "the", "my", "please",
                    "dollars", "dollar", "sgd", "s", "bucks", "some", "money", "cash", "it", "them", "him", "her",
                    "now", "today", "back", "for", "over", "across"}

    def parse(self, transcript: str, bank: BankView, turns: Sequence[AnswerTurn] = ()) -> ParseResult:
        self.last_trace = []
        result = self._parse_clauses(transcript, bank)
        for turn in turns:
            result = self._apply_turn(result, turn, bank)
        return result

    def _call(self, tool: str, fn, bank: BankView, **kw) -> dict:
        out = fn(bank, **kw)
        self.last_trace.append({"tool": tool, "input": kw, "output": out})
        return out

    def _parse_clauses(self, transcript: str, bank: BankView) -> ParseResult:
        intents: list[ParsedIntent] = []
        said: list[str] = []          # the words each intent was drafted from
        other: list[str] = []
        clauses = [c.strip() for c in self._SPLIT.split(transcript) if c and c.strip()]
        k = 0
        while k < len(clauses):
            clause = clauses[k]
            k += 1
            if self._ADD.search(clause) or (self._is_add_start(clause) and any(re.search(r"\bpayees?\b", c, re.I) for c in clauses[k:k + 3])):
                # "Add Alice Wong, Harbour Bank 123-456-7890, as a new payee": the add request runs until the next
                # clause with a payment verb.
                while k < len(clauses) and not (self._VERB.search(clauses[k]) and not self._ADD.search(clauses[k])):
                    clause, k = f"{clause} {clauses[k]}", k + 1
                intents.append(self._add_intent(clause, bank))
                said.append(clause)
                continue
            if self._VERB.search(clause):
                for piece in self._split_compound(clause, bank):
                    intents.append(self._intent_for(piece, bank))
                    said.append(piece)
                continue
            # A fragment with no verb ("pay my SP bill. $182.40", "Move a grant. To my savings"): ASR punctuation
            # cut a payment in two. Re-read it with the payment before it, if that fills what was missing.
            merged = self._intent_for(f"{said[-1]} {clause}", bank) if intents and self._incomplete(intents[-1]) else None
            if merged and self._completes(intents[-1], merged):
                intents[-1], said[-1] = merged, f"{said[-1]} {clause}"
            else:
                other.append(clause)
        return ParseResult(intents=intents, non_transaction_requests=other)

    def _split_compound(self, clause: str, bank: BankView) -> list[str]:
        """A second payment joined by "and" with no verb ("Move a grand to my savings and SP bill $182.40").
        Split at an "and" only when both sides name a different destination and each has its own amount;
        anything less stays one clause (the resolver and checks then ask or freeze)."""
        for m in self._AND.finditer(clause):
            left, right = clause[:m.start()].strip(), clause[m.end():].strip()
            here, there = self._destination(left, bank), self._destination(right, bank)
            if here and there and not here & there and extract_amounts(left) and extract_amounts(right):
                return [left, *self._split_compound(right, bank)]
        return [clause]

    def _destination(self, text: str, bank: BankView) -> frozenset[str] | None:
        """Ids of what `text` pays (PayNow proxy, saved payee or own account), with no tool calls."""
        body = self._REF.sub(" ", text)
        frm = self._FROM.search(body)
        if frm and self._match(frm.group(1), [(a.aliases, "account") for a in bank.accounts]):
            body = body.replace(frm.group(0), " ")
        proxies = extract_proxies(body)
        if proxies:
            return frozenset(proxies)
        groups = [(a.aliases, "account") for a in bank.accounts] + [(p.aliases, p.kind) for p in bank.payees]
        best = self._match(body, groups)
        if not best:
            return None
        ids = [a.account_id for a in bank.accounts if best[0] in a.aliases]
        ids += [p.payee_id for p in bank.payees if best[0] in p.aliases]
        return frozenset(ids)

    @staticmethod
    def _is_add_start(clause: str) -> bool:
        return bool(re.match(r"\s*(?:please\s+)?(?:add|save)\b", clause, re.I))

    def _add_intent(self, clause: str, bank: BankView) -> ParsedIntent:
        """An "add a new payee" request: name, and bank + account number or a PayNow proxy. No amount."""
        proxies = extract_proxies(clause)
        accounts = self._account_like(clause)
        bank_name = bank_in(clause)
        if proxies:
            self._call("lookup_paynow", lookup_paynow, bank, proxy=proxies[0])
        name = self._name_words(blank_proxies(clause))
        if name:
            self._call("search_payees", search_payees, bank, name=name)
        return ParsedIntent(action="add_payee", payee_name=name, payee_ref=None, paynow_proxy=proxies[0] if proxies else None,
                            amount=None, amount_text="", new_payee_bank=bank_name,
                            new_payee_account=accounts[0] if accounts and not proxies else None)

    @staticmethod
    def _account_like(text: str) -> list[str]:
        """Account numbers in an add request; also a too-short or too-long digit run, so the resolver can say
        what is wrong with it instead of asking the same question again."""
        clean = blank_proxies(text)
        return find_accounts(clean) or [re.sub(r"\D", "", m) for m in re.findall(r"\d(?:[ -]?\d){2,}", clean)]

    def _name_words(self, text: str) -> str:
        """What is left of an add request once the keywords, bank, numbers and filler are gone (max 4 words)."""
        low = " " + re.sub(r"[^a-z' ]", " ", text.lower()) + " "
        for words in sorted((w for ws in BANKS.values() for w in ws), key=len, reverse=True):
            low = low.replace(f" {words} ", " ")
        kept = [w for w in low.split() if w not in self._ADD_FILLER]
        return " ".join(kept[:4])

    def _heard_name(self, body: str) -> str:
        """The name of a payee that isn't saved, for the "Add as new payee / Pay by PayNow" question.
        "send 100 to bob" -> "bob"; "pay the gas bill 40" -> "gas bill". Empty when nothing name-like is left."""
        text = blank_proxies(body)
        for _, _, a, b in sorted(extract_amount_spans(text), key=lambda t: -t[2]):
            text = text[:a] + " | " + text[b:]
        m = re.search(r"\bto\s+([^|]+)", text, re.I) or re.search(self._VERB.pattern + r"\s+([^|]+)", text, re.I)
        if not m:
            return ""
        words = [w for w in re.sub(r"[^a-z' ]", " ", m.group(m.lastindex).lower()).split() if w not in self._NAME_FILLER]
        return " ".join(words[:4])

    @staticmethod
    def _incomplete(intent: ParsedIntent) -> bool:
        if intent.action == "add_payee":
            return False
        no_destination = intent.action != "paynow" and not intent.payee_name
        return no_destination or intent.amount is None

    @staticmethod
    def _completes(before: ParsedIntent, after: ParsedIntent) -> bool:
        """The merged reading fills a missing field and keeps every field that was already there."""
        if before.payee_name and (after.action, after.payee_name, after.payee_ref) != (before.action, before.payee_name, before.payee_ref):
            return False
        if before.amount is not None and after.amount != before.amount:
            return False
        if before.paynow_proxy and after.paynow_proxy != before.paynow_proxy:
            return False
        if after.ambiguity and not before.ambiguity:
            return False
        filled_destination = not before.payee_name and bool(after.payee_name)
        filled_amount = before.amount is None and after.amount is not None
        return filled_destination or filled_amount

    def _intent_for(self, clause: str, bank: BankView) -> ParsedIntent:
        """One clause with a verb -> one intent: action, payee, amount, source and reference."""
        accounts, payees = bank.accounts, bank.payees
        ref = self._REF.search(clause)
        body = self._REF.sub(" ", clause)
        frm = self._FROM.search(body)
        from_hint = frm.group(1) if frm and self._match(frm.group(1), [(a.aliases, "account") for a in accounts]) else None
        if from_hint:
            body = body.replace(frm.group(0), " ")
        proxies = extract_proxies(body)
        amounts = extract_amounts(body)
        new_account = new_bank = None

        if proxies or re.search(r"\bpay\s?now\b", body, re.I):
            action, payee_name = "paynow", ""
            if proxies:       # F3: "send Jayden 50 to 9123 4567": keep the name unless it is someone saved
                name = self._name_near_number(body)
                if name and not self._match(name, [(a.aliases, "a") for a in accounts] + [(p.aliases, p.kind) for p in payees]):
                    payee_name = name
        else:
            own = self._match(body, [(a.aliases, "account") for a in accounts])
            payee = self._match(body, [(p.aliases, p.kind) for p in payees])
            if payee and (not own or len(payee[0]) >= len(own[0])):
                payee_name, kind = payee
                action = {"person": "payee_transfer", "biller": "bill_payment", "card": "card_payment"}[kind]
            elif own:
                action, payee_name = "own_transfer", own[0]
            else:
                action, payee_name = "payee_transfer", self._name_near_number(body, accounts=False) or self._heard_name(body)
                found = find_accounts(body) if payee_name else []
                if found:     # F3: "send Jayden 50 to Harbour Bank 1234567890" (an unsaved person and an account number)
                    new_account, new_bank = found[0], bank_in(body)
                    amounts = extract_amounts(self._without_account(body, found[0]))

        payee_ref = from_ref = None
        if from_hint or action == "own_transfer":
            accts = self._call("list_my_accounts", list_my_accounts, bank)["accounts"]
            ids = {a.account_id for a in accounts if from_hint and self._match(from_hint, [(a.aliases, "a")])}
            from_ref = next((a["account_ref"] for a in accts if a["account_ref"] in ids), None)
            if action == "own_transfer":
                payee_ref = next((a.account_id for a in accounts if self._match(payee_name, [(a.aliases, "a")])), None)
        if action == "paynow" and proxies:
            self._call("lookup_paynow", lookup_paynow, bank, proxy=proxies[0])
        elif action != "own_transfer" and payee_name:
            hits = self._call("search_payees", search_payees, bank, name=payee_name)["matches"]
            payee_ref = hits[0]["payee_ref"] if len(hits) == 1 else None
        ambiguity = "I heard more than one amount. Which one is correct?" if len(amounts) > 1 else None
        return ParsedIntent(
            action=action, payee_name=payee_name, payee_ref=payee_ref, from_account_ref=from_ref,
            paynow_proxy=proxies[0] if proxies else None, from_account=from_hint,
            amount=amounts[0][0] if amounts else None,
            amount_text=amounts[0][1] if amounts else "",
            currency="SGD", reference=ref.group(1) if ref else None, ambiguity=ambiguity,
            new_payee_account=new_account, new_payee_bank=new_bank,
        )

    _NUMBER_FILLER = {"by", "through", "thru", "using", "via", "paynow", "pay", "now", "number", "account", "acct", "bank", "mobile", "phone", "uen",
                      "nric", "fin", "at", "on", "with", "using", "my"}

    def _name_near_number(self, body: str, accounts: bool = True) -> str:
        """The unsaved person's name in a request that also gives a PayNow number or an account number:
        "send jayden 50 to 9123 4567" -> "jayden". The words after the verb, else after "to"."""
        text = blank_proxies(body)
        for _, _, a, b in sorted(extract_amount_spans(text), key=lambda t: -t[2]):
            text = text[:a] + " | " + text[b:]
        for acct in find_accounts(text):
            text = self._without_account(text, acct)
        bad = self._NAME_FILLER | self._NUMBER_FILLER | {w for ws in BANKS.values() for w in " ".join(ws).split()}
        for pattern in (self._VERB.pattern + r"\s+([^|]+)", r"\bto\s+([^|]+)"):
            m = re.search(pattern, text, re.I)
            if m:
                words = [w for w in re.sub(r"[^a-z' ]", " ", m.group(m.lastindex).lower()).split() if w not in bad]
                if words:
                    return " ".join(words[:4])
        return ""

    @staticmethod
    def _without_account(text: str, digits: str) -> str:
        """`text` with the (spaced or dashed) account number `digits` blanked out."""
        for m in ACCOUNT_RE.finditer(text):
            if re.sub(r"\D", "", m.group(0)) == digits:
                return text[:m.start()] + " " * (m.end() - m.start()) + text[m.end():]
        return text

    def _apply_turn(self, result: ParseResult, turn: AnswerTurn, bank: BankView) -> ParseResult:
        """Refine the one intent the answer is about. Unknown index: the answer changes nothing."""
        if not 0 <= turn.intent_index < len(result.intents):
            return result
        intent = result.intents[turn.intent_index]
        update = self._turn_update(intent, turn, bank)
        if not update:
            return result
        intents = list(result.intents)
        intents[turn.intent_index] = intent.model_copy(update=update)
        return result.model_copy(update={"intents": intents})

    def _turn_update(self, intent: ParsedIntent, turn: AnswerTurn, bank: BankView) -> dict:
        text = turn.text.strip()
        if turn.field in ("payee", "pay_number"):
            return self._payee_update(intent, text, bank)
        if turn.field == "new_payee":
            return self._new_payee_update(turn, text, bank)
        if turn.field == "source":
            acct = next((a for a in bank.accounts if self._match(text, [(a.aliases, "a")])), None)
            return {"from_account": text, "from_account_ref": acct.account_id} if acct else {}
        if turn.field == "reference":
            m = self._REF.search(text) or self._BARE_REF.search(text)
            return {"reference": m.group(1)} if m else {}
        # amount, or a parser-flagged ambiguity ("which amount?"): take the amount said in the answer
        amounts = extract_amounts(text)
        if amounts:
            return {"amount": amounts[0][0], "amount_text": amounts[0][1], "ambiguity": None}
        return {}

    def _new_payee_update(self, turn: AnswerTurn, text: str, bank: BankView) -> dict:
        """Answer to a new-payee question: the name, or bank / account number / PayNow proxy."""
        if turn.clarification_id.endswith("-new_payee_name"):
            name = self._name_words(blank_proxies(text))
            return {"payee_name": name} if name else {}
        update: dict = {}
        proxies = extract_proxies(text)
        if proxies:
            self._call("lookup_paynow", lookup_paynow, bank, proxy=proxies[0])
            update.update(paynow_proxy=proxies[0], new_payee_account=None)
        elif (accounts := self._account_like(text)):
            update.update(new_payee_account=accounts[0], paynow_proxy=None)
        if (b := bank_in(text)):
            update["new_payee_bank"] = b
        return update

    def _payee_update(self, intent: ParsedIntent, text: str, bank: BankView) -> dict:
        proxies = extract_proxies(text)
        if intent.action == "paynow" or (proxies and intent.action == "payee_transfer"):
            # A PayNow number for a PayNow question, or for an unknown payee ("Pay by PayNow", or just the number)
            if proxies:
                self._call("lookup_paynow", lookup_paynow, bank, proxy=proxies[0])
                return {"action": "paynow", "paynow_proxy": proxies[0]}
            return {}
        if intent.action == "payee_transfer" and intent.payee_name and not proxies and (accts := find_accounts(text)):
            # F3: a bank account number typed for an unsaved person ("jayden" asked for a number)
            return {"new_payee_account": accts[0], "new_payee_bank": bank_in(text)}
        if intent.action == "payee_transfer" and re.fullmatch(r"\s*add(?: (?:as|a|them|him|her))*(?: (?:a|new))* payee\s*", text.lower()):
            return {"action": "add_payee"}
        if intent.action == "own_transfer":
            acct = next((a for a in bank.accounts if self._match(text, [(a.aliases, "a")])), None)
            return {"payee_name": text, "payee_ref": acct.account_id} if acct else {}
        # "John" + typed "Lim": try the combined name, then the answer alone; exactly one hit wins.
        for query in (f"{intent.payee_name} {text}".strip(), text):
            if not query:
                continue
            hits = self._call("search_payees", search_payees, bank, name=query)["matches"]
            if len(hits) == 1:
                return {"payee_name": query, "payee_ref": hits[0]["payee_ref"]}
        # "send 50" + typed "jayden": no saved match, but it names someone. Keep the name so the resolver can offer
        # the unknown-payee options (near misses / add / PayNow) instead of asking "Who should receive...?" again.
        if intent.action == "payee_transfer" and not intent.payee_name and not re.search(r"paynow", text, re.I) \
                and not name_problem(clean_name(text)):
            return {"payee_name": text}
        return {}

    @staticmethod
    def _match(text: str, groups: list[tuple[list[str], str]]) -> tuple[str, str] | None:
        low = " " + re.sub(r"[^a-z ]", " ", text.lower()) + " "
        best: tuple[str, str] | None = None
        for aliases, kind in groups:
            for alias in aliases:
                if f" {alias} " in low and (best is None or len(alias) > len(best[0])):
                    best = (alias, kind)
        return best


def get_parser():
    """Pick the parser from DCTA_PARSER: rules (default) | auto | claude.

    rules: offline RuleParser. auto: Claude if credentials are present, else rules. claude: force Claude.
    An unknown value raises instead of silently picking a parser (fail closed).
    """
    return ClaudeParser() if config.use_claude() else RuleParser()
