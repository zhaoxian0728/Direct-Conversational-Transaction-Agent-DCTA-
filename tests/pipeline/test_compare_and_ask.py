"""Compare through the real flow step, and the one reserved question when the two readings differ."""
import json

import pytest

from backend.pipeline import flow as agent_flow
from backend.pipeline.agent_models import BlindAnswer, FlowState, ParserAnswer
from backend.pipeline.conversation import Option, ReplyItem
from backend.pipeline.validation import differences
from tests.helpers.live import BOTH, blind, heard
from tests.helpers.parser import FakeParser, asks, final, pay, q, small_bank
from tests.pipeline.test_prompts_and_rules import VAL, _rows

KIND = {"P": "person", "B": "bill", "C": "card", "A": "own_account"}


@pytest.fixture(autouse=True)
def fake_calls_allowed(monkeypatch):
    monkeypatch.setenv("CLAUDE_MODE", "live")              # the clients are fakes: nothing leaves this computer


BANK = small_bank([{"ref": r, "name": n[0], "also_called": n[1:], "kind": KIND[r[0]]} for r, n in VAL["payees"].items()],
                  [{"ref": r, "name": n[0], "also_called": n[1:]} for r, n in VAL["accounts"].items()])


class AskingParser(FakeParser):
    """Asks one question per point, with what the point says must be offered. `told` keeps the check_result."""
    def __init__(self, state):
        super().__init__()
        self.state, self.told = state, None

    def create(self, **body):
        self.told = body["messages"][-1]["content"]
        self.turns = [asks(*[q(p.n or 9, "Which one did you mean?", *(p.offers or [("meaning", "yes"), ("meaning", "no")])) for p in self.state.unclear])]
        return super().create(**body)


def state_of(case):
    state = FlowState(listed=["list_saved_payees", "list_my_accounts"], dropped=case.get("dropped", []), parser_message="Done with that.")
    c = state.conversation
    c.add_request(case["words"])
    shown = {}
    for key, ref in case.get("options", {}).items():
        question, _ = map(int, key.split(","))
        kind = "account" if ref in VAL["accounts"] else "payee" if ref in VAL["payees"] else "number"
        shown.setdefault(question, []).append(Option(kind=kind, value=ref, page_text=ref, agent_text=ref))
    for options in shown.values():
        c.ask("parser", "Which one?", options)
    for e in c.said:
        c.screen(e.id, [e.text], [])
    rows = _rows(case["parser"], False)
    for r in rows:
        del r["status"]
        r["payee"]["kind"], r["reference_said"] = KIND.get((r["payee"]["ref"] or "P")[0]), None
    state.parser_answer = ParserAnswer.model_validate({"payments": rows, "left_out": case.get("left_out", []), "typo_fixes": [], "message": None})
    state.blind_answer = BlindAnswer.model_validate({"payments": _rows(case["blind"], True)})
    return state


@pytest.mark.parametrize("case", VAL["cases"], ids=lambda c: c["id"])
def test_every_validation_case_through_the_flow_step(case):
    state = state_of(case)
    client = AskingParser(state)
    result = agent_flow.compare(state, BANK, agent_flow.Clients(parser=client))
    named = sorted("missing" if p.n is None else f"{p.n} {p.field}" for p in state.unclear)
    assert named == sorted(case["issues"])
    if case["issues"]:
        assert result.kind == "ask" and state.validation_rounds == 1 and state.ask_rounds == 0 and state.parser_answer is None
        assert client.told == "<check_result>" + "\n".join(p.text for p in state.unclear) + "</check_result>"
        return
    kept = [p.n for p in state.parser_answer.payments if p.n not in state.dropped]
    assert client.bodies == [] and [d.n for d in result.drafts] == kept
    assert result.kind == ("drafts_ready" if kept else "nothing_to_do") and (kept or result.message == "Done with that.")


# ---------- the texts, word for word ----------

def differ(parser, blind_, words="x", **case):
    state = state_of({"words": words, "parser": parser, "blind": blind_, **case})
    return [(p.text, p.offers) for p in differences.find(state, BANK)]


RACHEL = {"to": "rachel", "ref": "P-RACHEL", "amt": "50.00"}


@pytest.mark.parametrize("parser,heard_,text,offers", [
    (RACHEL, {"to": "rachel lim", "amt": "50.00"},
     'Payment 1: the payee can also be read as "rachel lim", which is not exactly a saved name. Ask the customer who they mean.', []),
    (RACHEL, {"to": "wei ling", "amt": "50.00"},
     'Payment 1: the payee can also be read as "wei ling", which is P-WEILING. Ask the customer who they mean, offering both.',
     [("payee", "P-WEILING"), ("payee", "P-RACHEL")]),
    ({"to": "rachel", "amt": "50.00"}, {"to": "rachel", "amt": "50.00"},
     'Payment 1: the payee can also be read as "rachel", which is P-RACHEL. Ask the customer who they mean, offering both.', [("payee", "P-RACHEL")]),
    (RACHEL, {"to": "rachel", "num": "9000 1111", "amt": "50.00"},
     "Payment 1: the customer named a saved payee and also gave a different number. Ask where the money should go, offering the saved payee and the number.",
     [("payee", "P-RACHEL"), ("number", "9000 1111")]),
    ({"to": "ben", "num": "9000 2222", "amt": "50.00"}, {"to": "ben", "num": "9000 1111", "amt": "50.00"},
     'Payment 1: the payee can also be read as "9000 1111", which is not exactly a saved name. Ask the customer who they mean.', []),
    (RACHEL, {"to": "rachel", "amt": "1.20"}, "Payment 1: the amount can be read as 50.00 or 1.20. Ask the customer which, offering both.",
     [("amount", "50.00"), ("amount", "1.20")]),
    (RACHEL, {"to": "rachel"}, "Payment 1: the amount may not have been given. Ask the customer how much.", []),
    (RACHEL, {"to": "rachel", "amt": "50.00", "src": "savings"},
     "Payment 1: the money could come from A-EVERY or A-SAVE. Ask the customer which, offering both.", [("account", "A-EVERY"), ("account", "A-SAVE")]),
    (RACHEL, {"to": "rachel", "amt": "50.00", "src": "my wedding fund"},
     "Payment 1: that is not one of the customer's accounts. Ask which account they mean, offering their accounts.", []),
    ({"to": "ben", "num": "9000 1111", "amt": "50.00"}, {"to": "ben", "num": "9000 1111", "amt": "50.00", "act": "add_payee"},
     "Payment 1: it is not clear whether to pay, or only to save the payee. Ask the customer.", []),
    (RACHEL, {"to": "rachel", "amt": "50.00", "st": "unsupported"},
     "Payment 1: the customer may not want this now. Ask whether to make it now.", []),
])
def test_the_fixed_texts(parser, heard_, text, offers):
    assert differ([parser], [heard_]) == [(text, offers)]


def test_the_text_for_an_amount_copied_from_a_payment_that_was_taken_back():
    heard_ = [{"to": "ben", "amt": "40.00", "st": "cancelled"}, {"to": "rachel", "of": 1}]
    assert differ([RACHEL], heard_) == [("Payment 1: the amount can be read as 50.00 or 40.00. Ask the customer which, offering both.",
                                         [("amount", "50.00"), ("amount", "40.00")])]


def test_a_payment_only_one_of_them_has():
    assert differ([RACHEL], []) == [("Payment 1: it is not clear that the customer asked for this. Ask whether they want it.", [])]
    assert differ([], [{"to": "garden gas", "amt": "88.00"}]) == [
        ('The words "garden gas" may be another payment. Ask whether the customer wants it.', [])]


# ---------- played with the real parser loop ----------

class Two:
    """agent_flow.run() with fakes for the parser and the blind check. The shield is not needed: every word is already kept."""
    def __init__(self, text, parser=(), blind_=()):
        self.state, self.text = FlowState(listed=[]), text
        self.state.conversation.add_request(text)
        self.parser, self.blind = FakeParser(), FakeParser()
        self.result = self.go(parser, blind_)

    def go(self, parser=(), blind_=()):
        for e in self.state.conversation.said:
            if e.kept is None:
                self.state.conversation.screen(e.id, [e.text], [])
        self.parser.turns, self.blind.turns = list(parser), list(blind_)
        self.result = agent_flow.run(self.state, BANK, agent_flow.Clients(parser=self.parser, blind=self.blind))
        self.state = self.result.state
        assert not self.parser.turns and not self.blind.turns, "a turn was not used"
        return self.result

    def reply(self, *answers, parser=(), blind_=()):
        items = [ReplyItem(question_id=x.id, option=a if isinstance(a, (int, str)) else None, text=a[0] if isinstance(a, tuple) else None)
                 for x, a in zip(self.state.conversation.open_questions(), answers, strict=True)]
        self.state.conversation.record_round(items, None)
        return self.go(parser, blind_)




def differs():
    t = Two("send rachel 120", [BOTH, final(pay(1, "send rachel 120", "rachel", "P-RACHEL", "120")), asks(q(1, "How much?", ("amount", "120.00"), ("amount", "12.00")))],
            [blind(heard(1, "send rachel 120", "rachel", "120", "12.00"))])
    assert t.result.kind == "ask" and t.state.validation_rounds == 1
    return t


R120 = pay(1, "send rachel 120", "rachel", "P-RACHEL", "120")
H = "send rachel 120"


def test_agreement_asks_nothing():
    t = Two(H, [BOTH, final(R120)], [blind(heard(1, H, "rachel", "120"))])
    assert t.result.kind == "drafts_ready" and t.result.drafts[0].amount == 120 and t.state.conversation.questions == []


def test_a_tap_settles_the_point_whatever_the_blind_check_says_then():
    t = differs()
    result = t.reply(1, parser=[final(R120)], blind_=[blind(heard(1, H, "rachel", "120", "12.00"))])
    assert result.kind == "drafts_ready" and result.drafts[0].amount == 120


def test_a_tap_settles_only_what_was_tapped():
    t = differs()
    result = t.reply(1, parser=[final(R120)], blind_=[blind(heard(1, H, "rachel", "120", src="rachel"))])
    assert (result.kind, result.stop_reason) == ("stop", "still_unclear") and "account" in result.detail["unclear"]


def test_the_draft_must_hold_the_tapped_value():
    t = differs()                                               # tapped 12.00, but the parser keeps 120: its own check refuses that twice
    result = t.reply(2, parser=[final(R120)] * 2, blind_=[blind(heard(1, H, "rachel", "120", "12.00"))])
    assert (result.kind, result.stop_reason) == ("stop", "parser_failed")


def test_a_typed_reply_settles_nothing_by_itself():
    t = differs()
    result = t.reply(("the first",), parser=[final(R120)], blind_=[blind(heard(1, H, "rachel", "120", "12.00"))])
    assert (result.kind, result.stop_reason, result.detail) == ("stop", "still_unclear", {"unclear": "how much to send to Rachel Goh"})
    t = differs()
    assert t.reply(("the first",), parser=[final(R120)], blind_=[blind(heard(1, H, "rachel", "120"))]).kind == "drafts_ready"


TWO_SAID = "rachel 50 and wei ling 60"
A, B = pay(1, "rachel 50", "rachel", "P-RACHEL", "50"), pay(2, "wei ling 60", "wei ling", "P-WEILING", "60")
HA, HB = heard(1, "rachel 50", "rachel", "50"), heard(2, "wei ling 60", "wei ling", "60")
OTHER = blind({**HA, "amount": {**HA["amount"], "value": "5.00"}}, {**HB, "amount": {**HB["amount"], "value": "6.00"}})


def two_points():
    return Two(TWO_SAID, [BOTH, final(A, B), asks(q(1, "How much for Rachel?", ("amount", "50.00"), ("amount", "5.00")),
                                                  q(2, "How much for Wei Ling?", ("amount", "60.00"), ("amount", "6.00")))], [OTHER])


def test_a_tap_beside_typed_text_settles_nothing_by_itself():
    t = two_points()
    result = t.reply(1, ("sixty",), parser=[final(A, B)], blind_=[blind({**HA, "amount": {**HA["amount"], "value": "5.00"}}, HB)])
    assert (result.stop_reason, result.detail["unclear"]) == ("still_unclear", "how much to send to Rachel Goh")
    t = two_points()                                            # two taps: both are settled
    assert t.reply(1, 1, parser=[final(A, B)], blind_=[OTHER]).kind == "drafts_ready"


def test_both_points_go_in_one_check_result():
    t = two_points()
    assert t.parser.last() == ("<check_result>Payment 1: the amount can be read as 50.00 or 5.00. Ask the customer which, offering both.\n"
                               "Payment 2: the amount can be read as 60.00 or 6.00. Ask the customer which, offering both.</check_result>")
    assert len(t.state.validation_questions) == 2


# ---------- the parser must ask ----------

LOW = blind(heard(1, H, "rachel", "120", "12.00"))
GOOD_ASK = asks(q(1, "How much?", ("amount", "120.00"), ("amount", "12.00")))
R12 = pay(1, H, "rachel", "P-RACHEL", "120", "12.00")
REFUSED = {
    "switches silently": final(R12), "answers the same again": final(R120), "offers one amount": asks(q(1, "Is it 120.00?", ("amount", "120.00"))),
    "offers other amounts": asks(q(1, "How much?", ("amount", "120.00"), ("amount", "1.20"))), "offers no amount": asks(q(1, "How much?")),
    "asks about another payment": asks(q(2, "How much?", ("amount", "120.00"), ("amount", "12.00"))),
}


@pytest.mark.parametrize("name", REFUSED)
def test_a_parser_that_does_not_ask_is_refused_once_then_stopped(name):
    t = Two(H, [BOTH, final(R120), REFUSED[name], GOOD_ASK], [LOW])
    assert t.result.kind == "ask" and len(t.state.conversation.questions) == 1 and t.state.validation_rounds == 1
    t = Two(H, [BOTH, final(R120), REFUSED[name], REFUSED[name]], [LOW])
    assert (t.result.kind, t.result.stop_reason) == ("stop", "parser_failed") and t.state.conversation.questions == [] and t.state.parser_answer is None


def test_both_accounts_must_be_offered():
    said = "use savings for this, 45 to rachel"
    p, b = pay(1, "45 to rachel", "rachel", "P-RACHEL", "45"), blind(heard(1, "45 to rachel", "rachel", "45", src="savings"))
    one, both = asks(q(1, "From savings?", ("account", "A-SAVE"))), asks(q(1, "From which account?", ("account", "A-SAVE"), ("account", "A-EVERY")))
    t = Two(said, [BOTH, final(p), one, both], [b])
    assert t.result.kind == "ask" and "offering both" in t.parser.last()[0]["content"] and t.state.account_tries == 0
    chosen = pay(1, "45 to rachel", "rachel", "P-RACHEL", "45", src="savings", src_ref="A-SAVE")
    assert t.reply(1, parser=[final(chosen)], blind_=[b]).drafts[0].from_account_ref == "A-SAVE"


def test_the_reserved_round_is_not_one_of_the_three():
    t = Two("pay wei", [BOTH, asks(q(1, "Which Wei?", ("payee", "P-WEILING"), ("payee", "P-WEIMING")))], [blind(heard(1, "pay wei", "wei"))])
    t.reply(1, parser=[asks(q(1, "How much?"))], blind_=[blind(heard(1, "pay wei", "wei", pick=(1, 1)))])
    t.reply(("some",), parser=[asks(q(1, "How much exactly?"))], blind_=[blind(heard(1, "pay wei", "wei", pick=(1, 1)))])
    assert t.state.ask_rounds == 3
    p = pay(1, "pay wei", "wei", "P-WEILING", "50")
    t.reply(("50",), parser=[final(p), asks(q(1, "Is it 50.00 or 5.00?", ("amount", "50.00"), ("amount", "5.00")))],
            blind_=[blind(heard(1, "pay wei", "wei", "50", "5.00", pick=(1, 1)))])
    assert t.result.kind == "ask" and (t.state.ask_rounds, t.state.validation_rounds) == (3, 1)


def test_a_typed_reply_that_adds_a_payment_may_still_be_asked_about():
    t = differs()
    more = ("120. and wei 5",)
    result = t.reply(more, parser=[asks(q(2, "Which Wei?", ("payee", "P-WEILING"), ("payee", "P-WEIMING")))], blind_=[blind(heard(1, H, "rachel", "120"))])
    assert result.kind == "ask" and (t.state.ask_rounds, t.state.validation_rounds) == (1, 1)
    result = t.reply(1, parser=[final(R120, pay(2, "wei 5", "wei", "P-WEILING", "5"))],
                     blind_=[blind(heard(1, H, "rachel", "120"), heard(2, "wei 5", "wei", "5", pick=(2, 1)))])
    assert result.kind == "drafts_ready" and len(result.drafts) == 2


def test_more_points_than_one_question_can_hold_stop():
    names = ["rachel", "wei ling", "wei ming", "grandma", "dentist"]
    refs = ["P-RACHEL", "P-WEILING", "P-WEIMING", "P-GRANDMA", "P-DENTAL"]
    said = ", ".join(f"{n} 50" for n in names)
    t = Two(said, [BOTH, final(*[pay(i, f"{n} 50", n, r, "50") for i, (n, r) in enumerate(zip(names, refs), 1)])],
            [blind(*[heard(i, f"{n} 50", n, "50", "5.00") for i, n in enumerate(names, 1)])])
    assert (t.result.stop_reason, t.result.detail["unclear"]) == ("still_unclear", "how much to send to Rachel Goh, or how much to send to Tan Wei Ling")


# ---------- one of them found nothing ----------

def test_only_the_parser_found_a_payment():
    t = Two(H, [BOTH, final(R120), asks(q(1, "Do you want to send Rachel 120.00?", ("meaning", "yes"), ("meaning", "no")))], [blind()])
    assert t.result.kind == "ask" and "not clear that the customer asked" in t.parser.last()
    result = t.reply(1, parser=[final(R120)], blind_=[blind()])                 # a yes settles nothing by itself
    assert (result.stop_reason, result.detail["unclear"]) == ("still_unclear", "whether you want to send S$120.00 to Rachel Goh")
    t = Two(H, [BOTH, final(R120), asks(q(1, "Do you want that?", ("meaning", "yes")))], [blind()])
    assert t.reply(1, parser=[final(R120)], blind_=[blind(heard(1, H, "rachel", "120"))]).kind == "drafts_ready"


def test_only_the_blind_check_found_a_payment():
    empty = final(message_="I can only make payments.")
    t = Two(H, [BOTH, empty, asks(q(1, "Do you want to pay Rachel?", ("meaning", "yes")))], [blind(heard(1, H, "rachel", "120"))])
    assert t.result.kind == "ask" and t.parser.last() == f'<check_result>The words "{H}" may be another payment. Ask whether the customer wants it.</check_result>'
    assert t.reply(1, parser=[final(R120)], blind_=[blind(heard(1, H, "rachel", "120"))]).kind == "drafts_ready"


def test_neither_found_one():
    t = Two("how are you", [final(message_="I can only make payments.")], [blind()])
    assert (t.result.kind, t.result.message) == ("nothing_to_do", "I can only make payments.")


# ---------- the blind check beside the parser ----------

def test_a_failed_blind_check_stops_and_a_dropped_one_is_counted():
    t = Two(H, [BOTH, final(R120)], [{"payments": [{}]}] * 2)
    assert (t.result.kind, t.result.stop_reason) == ("stop", "blind_failed")
    t = Two("pay wei 50", [BOTH, asks(q(1, "Which Wei?", ("payee", "P-WEILING"), ("payee", "P-WEIMING")))], [blind()])
    assert t.result.kind == "ask" and t.state.blind_answer is None and [c["purpose"] for c in t.state.calls].count("blind") == 1


def test_the_blind_check_reads_the_whole_conversation_again_and_nothing_else():
    t = differs()
    t.reply(1, parser=[final(R120)], blind_=[blind(heard(1, H, "rachel", "120"))])
    first, second = (b["messages"][0]["content"] for b in t.blind.bodies)
    assert first == f"<conversation>\n<customer_words>{H}</customer_words>\n</conversation>"
    assert '<tapped question="1">1</tapped>' in second and "S$120.00" in second
    everything = json.dumps([b["messages"] for b in t.blind.bodies])
    assert not any(x in everything for x in ("P-RACHEL", "check_result", "Rachel Goh", "A-EVERY", "****"))
