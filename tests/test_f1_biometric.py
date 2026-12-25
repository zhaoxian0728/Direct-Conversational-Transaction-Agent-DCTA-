"""F1: three biometric tries per payload. The backend counts; the page cannot reset the count."""
import os
import re
from pathlib import Path

import pytest

os.environ.setdefault("DCTA_PARSER", "rules")

from backend.bank.gateway import GatewayRejected  # noqa: E402
from backend.bank.signing import MockDevice  # noqa: E402
from backend.pipeline.offline.parser import RuleParser  # noqa: E402
from backend.pipeline.orchestrator import BIO_CANCELLED, Orchestrator  # noqa: E402
from backend.shared import config  # noqa: E402
from backend.shared.models import SessionState  # noqa: E402

HTML = (Path(__file__).resolve().parent.parent / "frontend" / "index.html").read_text(encoding="utf-8")
EXACT = "We couldn't verify it's you after 3 tries, so we cancelled this payment. Nothing was sent."


@pytest.fixture
def orc(tmp_path):
    return Orchestrator(db_path=tmp_path / "t.db", parser=RuleParser())


@pytest.fixture
def device(orc):
    d = MockDevice()
    orc.gateway.enrol(d.device_id, d.public_key_b64())
    return d


def draft(orc, text="send mum 800"):
    s = orc.start(text)
    assert s.state == SessionState.AWAITING_CONFIRMATION, s.freeze_reasons
    return s


def fail(orc, device, s):
    return orc.record_biometric(s.session_id, False, device.device_id)


def events(orc, s, name):
    return [e["data"] for e in orc.audit.entries(s.session_id) if e["event"] == name]


def test_message_is_exact():
    assert BIO_CANCELLED == EXACT and config.BIO_MAX_TRIES == 3


def test_first_and_second_failure_keep_the_session(orc, device):
    s = draft(orc)
    payload = s.payload_canonical
    assert s.view()["tries_left"] == 3
    s = fail(orc, device, s)
    assert s.state == SessionState.AWAITING_CONFIRMATION and s.payload_canonical == payload and s.view()["tries_left"] == 2
    s = fail(orc, device, s)
    assert s.state == SessionState.AWAITING_CONFIRMATION and s.payload_canonical == payload and s.view()["tries_left"] == 1
    assert [e["attempt"] for e in events(orc, s, "biometric_result")] == [1, 2]


def test_third_failure_cancels_and_clears_the_payload(orc, device):
    s = draft(orc)
    for _ in range(3):
        s = fail(orc, device, s)
    assert s.state == SessionState.CANCELLED and s.message == EXACT
    assert s.payload_canonical is None and s.step_up_token is None and s.demo_otp is None
    v = s.view()
    assert v["tries_left"] == 0 and v["payload_canonical"] is None and v["payload_hash"] is None
    assert [e["attempt"] for e in events(orc, s, "biometric_result")] == [1, 2, 3]
    assert events(orc, s, "cancelled") == [{"reason": "biometric_failed_3"}]
    assert orc.audit.verify()["ok"]


def test_later_calls_are_refused_after_cancel(orc, device):
    s = draft(orc)
    stale = s.payload_canonical
    sig = device.sign(stale, True)
    for _ in range(3):
        s = fail(orc, device, s)
    with pytest.raises(ValueError):
        orc.record_biometric(s.session_id, True, device.device_id)
    with pytest.raises(ValueError):
        orc.record_biometric(s.session_id, False, device.device_id)
    with pytest.raises(ValueError):
        orc.verify_step_up(s.session_id, "000000")
    before = orc.balances
    with pytest.raises(GatewayRejected) as e:           # the gateway refuses a payload whose session is CANCELLED
        orc.gateway.submit({"payload_canonical": stale, "signature": sig, "device_id": device.device_id})
    assert e.value.code == "NOT_VALIDATED"
    assert orc.balances == before and orc.get_session(s.session_id).state == SessionState.CANCELLED


def test_cancel_payment_also_leaves_nothing_signable(orc, device):
    s = draft(orc)
    stale = s.payload_canonical
    s = orc.cancel(s.session_id)
    assert s.state == SessionState.CANCELLED and s.payload_canonical is None
    with pytest.raises(GatewayRejected) as e:
        orc.gateway.submit({"payload_canonical": stale, "signature": device.sign(stale, True), "device_id": device.device_id})
    assert e.value.code == "NOT_VALIDATED"


def test_counts_are_per_session(orc, device):
    a = draft(orc)
    a = fail(orc, device, a)
    a = fail(orc, device, a)
    b = draft(orc, "send mum 100")                    # a new request supersedes the first session
    assert orc.get_session(a.session_id).state == SessionState.CANCELLED
    assert b.session_id != a.session_id and b.view()["tries_left"] == 3
    b = fail(orc, device, b)
    assert b.view()["tries_left"] == 2 and b.state == SessionState.AWAITING_CONFIRMATION


def test_a_pass_does_not_reset_the_count(orc, device):
    s = draft(orc)
    s = fail(orc, device, s)
    s = orc.record_biometric(s.session_id, True, device.device_id)
    assert s.view()["tries_left"] == 2
    s = fail(orc, device, s)
    assert s.view()["tries_left"] == 1
    s = fail(orc, device, s)
    assert s.state == SessionState.CANCELLED


def test_new_payload_resets_the_count(orc, device):
    s = draft(orc)
    s = fail(orc, device, s)
    s = fail(orc, device, s)
    assert s.bio_failures == 2
    orc._new_payload(s, s.payload_canonical)          # the hook F2 (edit) will use
    assert s.bio_failures == 0 and s.view()["tries_left"] == 3


def test_count_survives_a_restart(orc, device, tmp_path):
    s = draft(orc)
    s = fail(orc, device, s)
    again = Orchestrator(db_path=tmp_path / "t.db", parser=RuleParser())
    assert again.get_session(s.session_id).view()["tries_left"] == 2


def test_api_cannot_reset_the_count(tmp_path, monkeypatch):
    monkeypatch.setenv("DCTA_DB_PATH", str(tmp_path / "t.db"))
    import importlib

    from backend import main as app_module
    importlib.reload(app_module)
    from fastapi.testclient import TestClient

    c = TestClient(app_module.app)
    dev = MockDevice("BROWSER-1")
    c.post("/gateway/devices", json={"device_id": dev.device_id, "public_key": dev.public_key_b64()})
    s = c.post("/api/sessions", json={"text": "send mum 800"}).json()
    url = f"/api/sessions/{s['session_id']}/biometric"
    assert c.post(url, json={"passed": False, "device_id": dev.device_id}).json()["tries_left"] == 2
    # extra fields, other device ids and passes change nothing
    assert c.post(url, json={"passed": True, "device_id": "OTHER", "tries_left": 3, "bio_failures": 0}).json()["tries_left"] == 2
    assert c.post(url, json={"passed": False, "device_id": "OTHER"}).json()["tries_left"] == 1
    r = c.post(url, json={"passed": False, "device_id": dev.device_id}).json()
    assert r["state"] == "cancelled" and r["tries_left"] == 0 and r["message"] == EXACT and r["payload_canonical"] is None
    assert c.post(url, json={"passed": True, "device_id": dev.device_id}).status_code == 409
    assert c.get(f"/api/sessions/{s['session_id']}").json()["tries_left"] == 0
    assert c.post(f"/api/sessions/{s['session_id']}/step-up", json={"code": "000000"}).status_code == 409


# ---------- the page (static checks, same style as test_p4_a11y) ----------

def test_page_has_the_four_states_and_copy():
    for text in ("Verify it's you", "That didn't match", "Nothing was sent. Try again with your fingerprint or face.",
                 "One try left", "If the next try fails, this payment is cancelled.",
                 "You'll need to say or type the request again to start over.", "Try one last time",
                 "Payment cancelled", "Not sent", "No money left your account.", "Start again", "Cancel payment", "Try again",
                 "Payment cancelled. Nothing was sent.", "2 tries left", "1 try left"):
        assert text in HTML, text
    assert "Demo only:" in HTML and 'id="bioPass"' in HTML and 'id="bioFail"' in HTML and 'id="bioHash"' in HTML


def test_page_tries_bar_is_labelled_and_reads_the_backend_count():
    assert re.search(r'id="bioBar" role="img"', HTML) and 'setAttribute("aria-label", st.label)' in HTML
    assert "s.tries_left" in HTML and "triesLeft: typeof s.tries_left" in HTML
    assert "bio_failures" not in HTML                      # the page keeps no counter of its own


def test_page_buttons_do_what_the_spec_says():
    seg = HTML[HTML.index("function renderBio("):HTML.index("$(\"#bioFail\").onclick")]
    assert "tries === 3 ? () => { showModal(\"#bioModal\", false); flow = null; }" in seg   # a4 Cancel: modal only, no API call
    assert "bioStartAgain" in seg and "bioClose" in seg and "cancelPayment" in seg
    assert re.search(r"function bioStartAgain\(\) \{ bioClose\(\); micClicked\(\); \}", HTML)
    assert re.search(r"function bioClose\(\) \{[^}]*startAgain\(\);", HTML)
    assert "bioFocus();" in seg                               # focus moves to the main button of each state
    assert "/cancel" in HTML[HTML.index("async function cancelPayment()"):HTML.index("$(\"#cancelBtn\").onclick")]
