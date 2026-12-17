"""M0: Windows-safe encoding, .env loading and offline-by-default parser selection."""
from __future__ import annotations

import importlib

import pytest
from dotenv import load_dotenv

from dcta.audit import AuditLog
from dcta.parser import RuleParser, get_parser


def test_audit_round_trips_non_ascii(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl")
    log.write("S-1", "transcript_received", {"text": "café — S$50 ✓"})
    log.write("S-1", "note", {"text": "日本語"})
    assert log.entries()[0]["data"]["text"] == "café — S$50 ✓"
    assert log.verify() == {"ok": True, "entries": 2}
    assert b"\r\n" not in (tmp_path / "audit.jsonl").read_bytes()


def test_parser_defaults_to_rules_when_unset(monkeypatch):
    monkeypatch.delenv("DCTA_PARSER", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-real")  # creds alone must not switch to Claude
    assert isinstance(get_parser(), RuleParser)


def test_parser_rejects_unknown_value(monkeypatch):
    monkeypatch.setenv("DCTA_PARSER", "claud")
    with pytest.raises(ValueError, match="DCTA_PARSER"):
        get_parser()


def test_dotenv_does_not_override_real_env(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("DCTA_PARSER=claude\nDCTA_M0_ONLY_IN_FILE=yes\n", encoding="utf-8")
    monkeypatch.setenv("DCTA_PARSER", "rules")
    monkeypatch.delenv("DCTA_M0_ONLY_IN_FILE", raising=False)
    load_dotenv(env, override=False)
    import os
    assert os.environ["DCTA_PARSER"] == "rules"
    assert os.environ["DCTA_M0_ONLY_IN_FILE"] == "yes"
    monkeypatch.delenv("DCTA_M0_ONLY_IN_FILE")


def test_m0_script_sp_bill_completes(tmp_path, monkeypatch):
    """M0 'done when': typed 'pay my SP bill 182.40' completes with the mock biometric."""
    monkeypatch.setenv("DCTA_PARSER", "rules")
    monkeypatch.setenv("DCTA_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    import app as app_module
    importlib.reload(app_module)
    from fastapi.testclient import TestClient

    from dcta.signing import MockDevice

    c = TestClient(app_module.app)
    assert c.get("/api/info").json() == {"parser": "rules"}
    dev = MockDevice("BROWSER-M0")
    assert c.post("/gateway/devices", json={"device_id": dev.device_id, "public_key": dev.public_key_b64()}).status_code == 200

    s = c.post("/api/sessions", json={"text": "pay my SP bill 182.40"}).json()
    assert s["state"] == "awaiting_confirmation"
    assert s["confirmation"][0]["to"] == "SP Group" and s["confirmation"][0]["amount"] == "SGD 182.40"

    c.post(f"/api/sessions/{s['session_id']}/biometric", json={"passed": True, "device_id": dev.device_id})
    sig = dev.sign(s["payload_canonical"], True)
    r = c.post("/gateway/payments", json={"payload_canonical": s["payload_canonical"], "signature": sig,
                                          "device_id": dev.device_id})
    assert r.status_code == 200 and r.json()["accepted"]
    assert c.get(f"/api/sessions/{s['session_id']}").json()["state"] == "executed"
    assert c.get("/api/audit").json()["chain"]["ok"]
