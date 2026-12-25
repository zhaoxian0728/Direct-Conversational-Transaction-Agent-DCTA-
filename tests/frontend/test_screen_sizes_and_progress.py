"""Layout at every width, scrolling, the unsaved-payee card and the progress steps. The page's own functions
run in Node; how it looks was checked in a browser."""
import json
import re
import shutil
import subprocess

import pytest

from backend.bank.new_payee import ACCOUNT_PROBLEM
from backend.pipeline.resolver import SKIP_OPTION, payee_option
from backend.shared.models import SessionState
from tests.bank.test_unsaved_payee import NO, device, orc, sign  # noqa: F401 - fixtures
from tests.frontend.test_live_questions_page import fn
from tests.frontend.test_page_layout import HTML
from tests.pipeline.test_live_requests import hadi, live  # noqa: F401 - live is a fixture


@pytest.fixture(autouse=True)
def fake_calls_allowed(monkeypatch):
    monkeypatch.setenv("CLAUDE_MODE", "live")              # the clients are fakes: nothing leaves this computer


def const(name: str) -> str:
    m = re.search(rf"^const {name} = .*?;(?=\s*(?://.*)?$)", HTML, re.M | re.S)
    assert m, name
    return m.group(0)


def js(expr: str, *names: str, **data):
    """The value of `expr`, with the page's own constants and functions `names`, and `data` as variables."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    parts = [fn(n) if re.search(rf"^(?:async )?function {n}\(", HTML, re.M) else const(n) for n in names]
    given = [f"const {k} = {json.dumps(v)};" for k, v in data.items()]
    code = "\n".join([*given, *parts, f"process.stdout.write(JSON.stringify({expr}) ?? 'null');"])
    return json.loads(subprocess.run([node, "-e", code], capture_output=True, text=True, encoding="utf-8", check=True).stdout)


# ---------- 1. resizing ----------

def test_the_page_can_shrink():
    assert "min-width:1180px" not in HTML and "container:main / inline-size" in HTML
    for limit in ("@container main (max-width:759px)", "@container main (max-width:519px)", "@media (max-width:899px)", "@media (max-width:599px)"):
        assert limit in HTML
    assert 'id="asstOpen"' in HTML and "Pay with the assistant</button>" in HTML and 'aria-label="Close the assistant"' in HTML and 'id="menuBtn"' in HTML


def test_the_chat_scrolls_instead_of_squeezing_its_boxes():
    """A payment row has a min-height, so without this a short window cuts the row and its second line of text falls out of the box."""
    assert "#chat > * { flex-shrink:0; }" in HTML


def test_behind_the_scenes_and_the_offline_label_stay_reachable_on_small_screens():
    nav = HTML[HTML.index('<nav class="sidenav"'):HTML.index("</nav>")]
    assert 'id="navScenes"' in nav and "Offline mode: simple requests only" in nav
    assert '$("#navScenes").onclick = () => { setMenu(false); openDrawer(); };' in HTML


def test_only_phones_hide_the_second_edit_button():
    assert HTML.count("#confirmModal #editBtn { display:none; }") == 1
    assert HTML.index("@media (max-width:599px) {\n    .topbar") < HTML.index("#confirmModal #editBtn { display:none; }")


# ---------- 2. scrolling ----------

@pytest.mark.parametrize("top, last, most, up", [(500, 500, 900, False), (480, 500, 900, False), (300, 500, 900, True), (900, 500, 900, False), (200, 500, 200, False)])
def test_scrolled_up_is_measured_from_where_the_page_put_them(top, last, most, up):
    assert js("scrolledUp(top, last, most)", "scrolledUp", top=top, last=last, most=most) is up        # the last: the content got shorter


@pytest.mark.parametrize("start, top, most, more", [(900, 200, 1200, True), (500, 200, 1200, True), (500, 488, 1200, False), (900, 700, 700, False), (100, 700, 900, False)])
def test_the_button_shows_only_while_there_is_more_to_see(start, top, most, more):
    assert js("canShowMore(start, top, most)", "canShowMore", start=start, top=top, most=most) is more


def test_a_reply_goes_to_its_start_or_offers_the_button():
    f = fn("beginReply")
    assert "isTyping() || scrolledUp(" in f and "toStart(b.start)" in f and "showMissed(" in f and "scrollChat" not in HTML
    assert "↓ New message</button>" in HTML and "preventScroll: true" in fn("calmFocus")


# ---------- 3 and 4. the card ----------

@pytest.mark.parametrize("rows, gone, text", [
    ([("Ashleigh", "S$20.00"), ("Mum", "S$50.00")], [], "If you skip it, Mum still gets S$50.00."),
    ([("Ashleigh", "S$20.00"), ("Mum", "S$50.00"), ("SP", "S$9.10")], [], "If you skip it, Mum still gets S$50.00 and SP still gets S$9.10."),
    ([("Ashleigh", "S$20.00"), ("Mum", None)], [], "If you skip it, the payment to Mum stays."),
    ([("Ashleigh", "S$20.00"), ("Ben", "No money moves")], [], "If you skip it, Ben is still added."),
    ([("Ashleigh", "S$20.00"), ("Mum", "S$50.00")], [1], ""),
    ([("Ashleigh", "S$20.00")], [], "")])
def test_which_payments_stay(rows, gone, text):
    rows = [{"to": to, "amount": amount, "missing": [] if amount else ["amount"]} for to, amount in rows]
    assert js("staysText(paymentsLeft(rows, new Set(gone), 0))", "paymentsLeft", "staysText", rows=rows, gone=gone) == text


@pytest.mark.parametrize("rows, name, title", [
    ([{"amount": "S$5.30"}], "Ashleigh", "Payment to Ashleigh cancelled"), ([{"amount": "S$5.30"}], "", "Payment cancelled"),
    ([{"amount": "S$5.30"}, {"amount": None}], "Ashleigh", "2 payments cancelled"), ([{"amount": "No money moves"}], "Ben", "Adding Ben cancelled"), ([], "Ashleigh", "Payment to Ashleigh cancelled")])
def test_the_cancelled_card(rows, name, title):
    assert js("cancelledTitle(rows, name)", "cancelledTitle", rows=rows, name=name) == title
    assert '"Nothing was sent. You can start a new payment below."' in fn("foldCancelled")


@pytest.mark.parametrize("source, request_spoken, ending", [("typed", False, "Please check it."), ("typed", True, "Please check it."), ("heard", False, "Please say it again."),
                                                            ("said", True, "Please say it again."), ("said", False, "Please check it.")])
def test_the_ending_follows_how_the_number_was_given(source, request_spoken, ending):
    got = js("(request_spoken && spokenRequests.add('S'), numberText(text, wasSpoken(source, 'S')))", "spokenRequests", "numberText", "wasSpoken",
             source=source, request_spoken=request_spoken, text=ACCOUNT_PROBLEM)
    assert got == ACCOUNT_PROBLEM.replace("Please say it again.", ending)


def test_the_number_box():
    f = fn("numberCard")
    assert "You typed this" not in f and "Heard, please check" in f and "From what you said" in f
    empty = f[f.index("const refresh"):f.index("st.timer = setTimeout")]
    assert all(x in empty for x in ('pill("")', '"numHeard").hidden = true', '"numKind").textContent = ""'))
    start = f[f.index("const refresh"):f.index("if (!v) {")]
    assert "showProblem(false)" in start and '"numGo").disabled = true' in start                  # before the check answers
    assert "showProblem(st.away)" in f and '"Skip this payment" : "Cancel this payment"' in f


def test_offline_a_skipped_payment_leaves_the_other(orc, device):  # noqa: F811
    s = orc.start("send jayden 50 and send mum 60")
    assert [c.kind for c in s.clarifications] == ["number_card"] and [r["to"] for r in s.progress] == ["Jayden", "Mum"]
    s = orc.answer(s.session_id, {"c0-other": SKIP_OPTION})
    assert (s.state, s.freeze_reasons) == (SessionState.AWAITING_CONFIRMATION, [])
    assert [(d.payee_id, d.amount) for d in s.drafts] == [("P-MUM", 60)] and sign(orc, device, s)["accepted"]


def test_offline_one_of_two_cards_skipped(orc):  # noqa: F811
    s = orc.start("send jayden 50 and send siew 60")
    s = orc.answer(s.session_id, {"c0-other": SKIP_OPTION, "c1-number": "9876 5432"})
    while s.state == SessionState.NEEDS_CLARIFICATION:
        s = orc.answer(s.session_id, {c.clarification_id: NO for c in s.clarifications})
    assert s.freeze_reasons == [] and [(d.recipient, d.amount) for d in s.drafts] == [({"proxy": "98765432"}, 60)]


def test_offline_any_saved_payee_can_be_chosen_on_the_card(orc, device):  # noqa: F811
    for p in [p for p in orc.bank().payees if p.kind == "person"]:
        s = orc.start("send jayden 50")
        s = orc.answer(s.session_id, {"c0-payee": payee_option(p)})
        assert (s.state, s.freeze_reasons) == (SessionState.AWAITING_CONFIRMATION, []), p.display_name
        assert [(d.payee_id, d.amount) for d in s.drafts] == [(p.payee_id, 50)]
    assert sign(orc, device, s)["accepted"]


def test_live_skipping_uses_the_same_answer(live):  # noqa: F811
    s = hadi(live)
    assert s.view()["progress"] and live.orc.answer(s.session_id, {"c0-other": SKIP_OPTION}).state == SessionState.CANCELLED


# ---------- 5. progress ----------

STEPS = ["heard", "screened", "drafted", "checked", "risk"]


def test_step_words():
    label = lambda *a: js("stepLabel(...a)", "STEP_WORDS", "stepLabel", a=list(a))  # noqa: E731
    assert [label(n, "waiting", None, False) for n in STEPS] == ["Heard you", "Check the message is safe", "Work out your payment", "Double-check against your words", "Check limits and account"]
    assert all(label(n, "running", None, False).endswith("…") for n in STEPS)
    assert label("screened", "done", None, False) == "Message checked" and label("screened", "done", "1 part(s) ignored", False) == "Unsafe part left out"
    assert label("drafted", "done", "2 payments", False) == "Drafted 2 payments" and label("drafted", "failed", None, False) == "Couldn't work out the payment"
    assert "Message is safe" not in HTML


def test_no_fake_progress_and_no_spinner_left():
    f = fn("checklist")
    assert f.count("setTimeout") == 1 and "Still working on it…" in f and "const SLOW_MS = 8000;" in HTML
    timer = f[f.index("setTimeout("):f.index("SLOW_MS")]
    assert "row(" not in timer
    end = f[f.index("end(failed)"):f.index("failedStep")]
    assert '=== "running") row(' in end and "clearTimeout(slow)" in end
    assert "@media (prefers-reduced-motion: reduce) { .ck.running .ic { animation:none; } }" in HTML


def test_nothing_new_is_sent_while_a_request_runs_but_cancel_works():
    submit = HTML[HTML.index('$("#composer").onsubmit'):HTML.index("/* ---------- results")]
    assert "if (voice || running || sending) return;" in submit and "if (running || sending) return;" in fn("micClicked")
    assert '$("#micBtn").disabled = !voice && (!!running' in fn("syncSend") and '"checking"' in fn("drawHead")
    cancel = fn("cancelRequest")
    assert cancel.index("run.held = true; stopStream();") < cancel.index("/cancel`") and "running.drop()" in cancel
    done = fn("finishRun")
    assert done.index("if (card.finished || card.held) return;") < done.index("render(s)")
    assert "if (card.dropped) return;" in fn("startedRun")


# ---------- 6. the drawer ----------

def test_the_closed_drawer_has_no_shadow():
    assert "box-shadow" not in re.search(r"  \.drawer \{([^}]*)\}", HTML).group(1) and "visibility:hidden" in re.search(r"  \.drawer \{([^}]*)\}", HTML).group(1)
    assert "box-shadow" in re.search(r"  \.drawer\.show \{([^}]*)\}", HTML).group(1)
