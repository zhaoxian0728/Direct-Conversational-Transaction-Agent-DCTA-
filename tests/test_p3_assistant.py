"""UI P3: assistant panel (header, idle suggestions, collapsed checks, draft rows, composer, Start again with)
and the Cards page restyle. Page-text checks plus offline parser checks for the prefill phrasings."""
import os
import re

import pytest

from tests.test_p1_shell import HTML, Tags

os.environ.setdefault("DCTA_PARSER", "rules")


def _fn(name: str) -> str:
    i = HTML.index(f"function {name}(")
    j = HTML.find("\nfunction ", i + 10)
    k = HTML.find("\n// ", i + 10)
    return HTML[i:min(x for x in (j, k) if x != -1)]


# ---------- header ----------

def test_header_title_lock_line_and_quiet_cancel():
    head = HTML[HTML.index('<div class="ahead">'):HTML.index('id="progressStrip"')]
    assert "Payments assistant" in head and "Nothing is sent until you confirm" in head
    t = Tags(); t.feed(head)
    btn = [a for tag, a in t.tags if a.get("id") == "headCancel"]
    assert btn == [{"type": "button", "class": "linkbtn", "id": "headCancel", "hidden": None}]


def test_header_button_only_while_a_request_is_open():
    f = _fn("drawHead")
    assert '["checking", "needs_clarification", "awaiting_confirmation"].includes(s.state)' in f
    assert '"New request" : "Cancel"' in f


# ---------- idle ----------

@pytest.mark.parametrize("gone", ["CHIPS", "trysay", "Try saying", ".chip", "Enter to send", 'class="hint"'])
def test_old_idle_chips_and_hint_are_gone(gone):
    assert gone not in HTML


def test_suggestions_only_prefill():
    assert 'data-prefill="${esc(x.prefill)}"' in _fn("suggestRow")
    for name in ("suggestions", "suggestRow", "showIdle"):
        assert "send(" not in _fn(name) and "api(" not in _fn(name), name


def test_suggestion_names_never_use_the_bank_nickname():
    # payee nicknames are bank free text (the seed has an injection in one); the page must not prefill them
    assert "nickname" not in _fn("suggestions") and "nickname" not in _fn("callName")


# ---------- checks, drafts ----------

def test_finished_checks_collapse_to_one_line_with_details():
    f = _fn("checkSummary")
    assert "Understood and checked twice" in f and "Details" in f
    assert "s.validation && s.validation.passed && s.blind && s.blind.passed" in f
    assert "checkSummary(s, card)" in _fn("finishRun")


def test_review_and_confirm_is_the_only_way_to_the_modal():
    calls = [m.start() for m in re.finditer(r"(?<!function )openConfirm\(s\)", HTML)]
    assert len(calls) == 1 and "Review and confirm" in HTML[calls[0] - 200:calls[0]]
    chat_code = HTML[HTML.index("/* ---------- chat basics"):HTML.index("function openConfirm(")]
    assert not re.search(r'el\("button"[^)]*"Pay[ "]', chat_code)


def test_matches_line_only_quotes_words_the_customer_said():
    f = _fn("matchText")
    assert "s.transcript" in f and "s.user_words" in f and "every(x => said.includes(" in f
    assert '"Matches your words"' in f


# ---------- composer ----------

def test_one_input_with_the_mic_inside():
    wrap = HTML[HTML.index('<div class="inputwrap" id="inputwrap">'):HTML.index("</form>")]
    assert 'id="text"' in wrap and 'id="micBtn"' in wrap
    f = _fn("setComposer")
    assert all(t in f for t in ("Or type your answer", "Say or type a new request", "Say or type a payment"))


# ---------- Start again with ----------

def test_start_again_with_is_prefill_only_and_matches_the_backend_message():
    from backend.pipeline.orchestrator import START_AGAIN
    m = re.search(r'const START_AGAIN_PREFIX = "([^"]+)";', HTML)
    assert m and START_AGAIN.startswith(m.group(1))
    plain = _fn("renderPlain")
    assert "b.dataset.prefill = text" in plain and "restartText(lastProgress.rows)" in plain
    assert "send(text)" not in plain


# ---------- Cards page ----------

def test_cards_page_has_no_gradient_or_card_shadow():
    assert "linear-gradient" not in HTML and "ccard" not in HTML
    for cls in (".acct", ".listcard", ".drow", ".srow", ".lrow"):
        for m in re.finditer(re.escape(cls) + r"[^{]*\{([^}]*)\}", HTML):
            assert "box-shadow" not in m.group(1), cls
    assert "cardTile(c)" in _fn("drawCards")


# ---------- the prefill phrasings work with the offline parser ----------

@pytest.fixture(scope="module")
def bank(tmp_path_factory):
    from backend.pipeline.offline.parser import RuleParser
    from backend.pipeline.orchestrator import Orchestrator
    return Orchestrator(db_path=tmp_path_factory.mktemp("p3") / "t.db", parser=RuleParser()).bank("CUST-0001")


@pytest.mark.parametrize("text, payee, amount", [
    ("Pay my SP Group bill 106.43", "B-SP", 106.43),       # bill suggestion + amount
    ("Send Priya Nair 150", "P-PRIYA", 150.0),             # most-paid person suggestion
    ("Send Mum 800", "P-MUM", 800.0),                      # bracket label as the call name
    ("Pay my credit card 300", "C-VP-VISA", 300.0),        # card suggestion + amount
    ("Send S$50.00 to mum", "P-MUM", 50.0),                # restartText shape (UI P4: S$ format)
])
def test_prefill_phrasings_resolve_offline(bank, text, payee, amount):
    from backend.pipeline.offline.parser import RuleParser
    from backend.pipeline.resolver import resolve
    drafts, questions = resolve(RuleParser().parse(text, bank).intents, {}, bank)
    assert not questions and [(d.payee_id, d.amount) for d in drafts] == [(payee, amount)]
