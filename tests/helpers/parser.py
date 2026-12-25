"""Shared by the parser agent tests: a fake Anthropic client for the parser, short ways to write its turns, and a small bank."""
import copy
import json

from anthropic.types.beta import BetaMessage

from backend.bank.queries import BankView
from backend.pipeline import flow as agent_flow
from backend.pipeline.agent_models import FlowState
from backend.pipeline.conversation import ReplyItem
from backend.pipeline.parser.check import to_intents
from backend.shared import config
from backend.shared.models import Account, Payee

PAYEES, ACCOUNTS = "list_saved_payees", "list_my_accounts"


def message(*blocks, stop="end_turn"):
    return BetaMessage.model_validate({
        "id": "m", "type": "message", "role": "assistant", "model": config.PARSER_MODEL, "stop_reason": stop, "stop_sequence": None,
        "content": [{"type": "thinking", "thinking": "", "signature": "sig"}, *blocks], "usage": {"input_tokens": 100, "output_tokens": 20}})


def final(*payments, left_out=(), typo_fixes=(), message_=None):
    return {"payments": list(payments), "left_out": [{"said": s, "reason": r} for s, r in left_out],
            "typo_fixes": [{"said": s, "read_as": r} for s, r in typo_fixes], "message": message_}


def pay(n, words, said=None, ref=None, amount=None, value=None, kind=None, number=None, bank_said=None, of=None, times="1", minus=(),
        src=None, src_ref=None, action="pay", reference=None):
    if kind is None:
        kind = "own_account" if (ref or "").startswith("A-") else "bill" if (ref or "").startswith("B-") else "person" if said else "unknown"
    if value is None and of is None and amount is not None:
        value = f"{float(amount):.2f}"
    return {"n": n, "action": action, "words": [words] if isinstance(words, str) else words, "payee": {"said": said, "kind": kind, "ref": ref},
            "number_said": number, "bank_said": bank_said,
            "amount": None if amount is None else {"said": amount, "value": value, "of_payment": of, "times": times, "minus": list(minus)},
            "source": {"said": src, "ref": src_ref}, "reference_said": reference}


def q(payment, text, *options):
    return {"payment": payment, "question": text, "options": [{"kind": k, "value": v} for k, v in options]}


def tools(*calls):
    """A turn that calls tools: a name, or (name, input)."""
    tools.n += 1
    blocks = [{"type": "tool_use", "id": f"tu_{tools.n}_{i}", "name": c if isinstance(c, str) else c[0], "input": {} if isinstance(c, str) else c[1]}
              for i, c in enumerate(calls)]
    return message(*blocks, stop="tool_use")


tools.n = 0


def asks(*questions):
    return tools(("ask_customer", {"questions": list(questions)}))


class FakeParser:
    """client.beta.messages.create. A dict is a final answer, an exception is raised, a callable runs first (to move a clock)."""

    def __init__(self, *turns):
        self.turns, self.bodies = list(turns), []
        self.beta = self.messages = self

    def create(self, **body):
        self.bodies.append(copy.deepcopy(body))
        out = self.turns.pop(0)
        if callable(out):
            out = out()
        if isinstance(out, Exception):
            raise out
        return message({"type": "text", "text": json.dumps(out)}) if isinstance(out, dict) else out

    def last(self, n=-1):
        """The content of the newest message the model was given."""
        return self.bodies[n]["messages"][-1]["content"]


class Talk:
    """One request, played against the parser step. The shield is played by keeping every word (`kept` can drop a text)."""

    def __init__(self, text, view, *turns):
        self.state, self.view, self.client = FlowState(), view, FakeParser(*turns)
        self.state.conversation.add_request(text)
        self.result = self.go()

    def go(self, *turns):
        self.client.turns += turns
        c = self.state.conversation
        for e in c.said:
            if e.kept is None:
                c.screen(e.id, [e.text], [])
        self.result = agent_flow.parser(self.state, self.view, agent_flow.Clients(parser=self.client))
        assert not self.client.turns, "a turn was not used"
        return self.result

    def reply(self, *answers, turns=()):
        """One answer per open question: an option number, "none", words in ("...",), or None."""
        items = []
        for question, a in zip(self.state.conversation.open_questions(), answers, strict=True):
            items.append(ReplyItem(question_id=question.id, option=a if isinstance(a, (int, str)) else None, text=a[0] if isinstance(a, tuple) else None))
        self.state.conversation.record_round(items, None)
        return self.go(*turns)

    def buttons(self, n=0):
        return [o["text"] for o in self.state.conversation.questions_view()[n]["options"]]

    @property
    def told(self):
        """The newest check_result, tool error or tool result as text."""
        content = self.client.last()
        return content if isinstance(content, str) else content[0]["content"]


def small_bank(payees, accounts=(), paynow=None):
    """`payees`: dicts as the parser sees them. `accounts` likewise; the first is the default."""
    kinds = {"person": "person", "bill": "biller", "card": "card"}
    accounts = accounts or [{"ref": "A-01", "name": "Everyday Account", "also_called": ["everyday"], "account": "****4471"}]
    return BankView(
        customer={"customer_id": "CUST-T", "name": "T", "kyc_status": "verified", "risk_rating": "low", "preferred_name": "T"},
        accounts=[Account(account_id=a["ref"], name=a["name"], aliases=a["also_called"], masked=a.get("account", "****0002"), balance=9000.0) for a in accounts],
        payees=[Payee(payee_id=p["ref"], display_name=p["name"], aliases=p["also_called"], kind=kinds[p["kind"]], bank=p.get("bank", "VoicePay"),
                      account_masked=p.get("account", "****0001"), typical_amount=100.0, added_days_ago=100.0) for p in payees],
        paynow=paynow or {}, default_source=accounts[0]["ref"])


def intents(talk):
    return to_intents(talk.state, talk.view)
