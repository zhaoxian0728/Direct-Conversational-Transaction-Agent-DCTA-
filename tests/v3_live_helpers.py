"""Shared by the Phase V tests: fake clients for all three agents, and one request played through the real orchestrator."""
import copy
import re
import threading

from backend.pipeline import flow as agent_flow
from backend.pipeline.conversation import ReplyItem
from backend.pipeline.offline.parser import RuleParser
from backend.pipeline.orchestrator import Orchestrator
from tests.v3_parser_helpers import ACCOUNTS, PAYEES, FakeParser, tools

BOTH = tools(PAYEES, ACCOUNTS)


def heard(n, words, to=None, amount=None, value=None, of=None, times="1", minus=(), pick=None, number=None, bank=None, src=None, src_pick=None,
          come=None, status="go", action="pay"):
    """One payment as the blind check returns it. `pick`, `src_pick`: (question, option). `come`: from_payment."""
    if value is None and of is None and amount is not None:
        value = f"{float(amount):.2f}"
    chosen = [{"question": p[0], "option": p[1]} if p else None for p in (pick, src_pick)]
    return {"n": n, "words": [words] if isinstance(words, str) else words, "status": status, "action": action, "payee": {"said": to, "chosen": chosen[0]},
            "number_said": number, "bank_said": bank,
            "amount": None if amount is None else {"said": amount, "value": value, "of_payment": of, "times": times, "minus": list(minus)},
            "source": {"said": src, "chosen": chosen[1], "from_payment": come}}


def blind(*payments):
    return {"payments": list(payments)}


class Agent(FakeParser):
    """A fake client that also writes down which agent was called. The parser and the blind check run at the same time."""
    def __init__(self, name, order):
        super().__init__()
        self.name, self.order = name, order

    def create(self, **body):
        self.order.append(self.name)
        return super().create(**body)


class KindShield:
    """Labels every customer text a payment. `labels` (sentence -> label) splits the texts into sentences; `signals`: scam signals for the whole request."""
    def __init__(self, order):
        self.order, self.bodies, self.labels, self.signals = order, [], {}, []
        self.beta = self.messages = self

    def create(self, **body):
        self.order.append("shield")
        self.bodies.append(copy.deepcopy(body))
        texts = re.findall(r"<customer_words>(.*?)</customer_words>", body["messages"][0]["content"], re.S)
        texts = [p for x in texts for p in (re.split(r"(?<=[.])\s+", x) if self.labels else [x])]
        parts = [{"quote": t, "meaning": "m", "reason": "r", "label": self.labels.get(t, "payment"),
                  "injection_type": "skip_check" if self.labels.get(t) == "injection" else None} for t in texts]
        removed = any(p["label"] == "injection" for p in parts)
        out = {"parts": parts, "scam_signals": [{"signal": s, "quote": q} for s, q in self.signals], "question": None,
               "customer_message": "I left that out." if removed else None}
        return FakeParser(out).create()


class Live:
    """The real flow with three fake clients."""
    def __init__(self, path, orc=None):
        self.order, self.lock = [], threading.Lock()
        self.shield, self.parser, self.blind = KindShield(self.order), Agent("parser", self.order), Agent("blind", self.order)
        self.clients = agent_flow.Clients(shield=self.shield, parser=self.parser, blind=self.blind)
        self.orc = orc or Orchestrator(db_path=path, parser=RuleParser(), flow=agent_flow.run)
        self.orc.flow, self.orc.flow_clients = agent_flow.run, self.clients
        self.s = None

    def _play(self, turns, answers, work):
        self.order.clear()
        self.parser.turns, self.blind.turns = list(turns), list(answers)
        self.s = work()
        assert not self.parser.turns and not self.blind.turns, "a turn was not used"
        return self.s

    def start(self, text, turns, *answers):
        return self._play(turns, answers, lambda: self.orc.start(text))

    def tap(self, *options, turns=(), answers=()):
        """One option per open question; None leaves it open, ("words",) types there."""
        ids = [q["question_id"] for q in self.s.view()["questions"]]
        items = [ReplyItem(question_id=i, option=o if isinstance(o, (int, str)) else None, text=o[0] if isinstance(o, tuple) else None)
                 for i, o in zip(ids, options, strict=True)]
        return self._play(turns, answers, lambda: self.orc.reply(self.s.session_id, items))

    def type(self, text, turns=(), answers=()):
        return self._play(turns, answers, lambda: self.orc.reply(self.s.session_id, [], text))

    def card(self, **values):
        """`c0_number="..."` answers the card field c0-number. No agent may be called."""
        got = self._play([], [], lambda: self.orc.answer(self.s.session_id, {k.replace("_", "-"): v for k, v in values.items()}))
        assert self.order == [], "an agent ran for a card"
        return got

    @property
    def told(self):
        """The <check_result> texts the parser was given in the last run."""
        return [m[len("<check_result>"):-len("</check_result>")] for b in self.parser.bodies[-1:] for m in
                (x["content"] for x in b["messages"]) if isinstance(m, str) and m.startswith("<check_result>")]
