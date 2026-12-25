import os

os.environ["DCTA_PARSER"] = "rules"


def test_api_flow(tmp_path, monkeypatch):
    monkeypatch.setenv("DCTA_DB_PATH", str(tmp_path / "t.db"))
    import importlib

    from backend import main as app_module
    importlib.reload(app_module)
    from fastapi.testclient import TestClient

    from backend.bank.signing import MockDevice

    c = TestClient(app_module.app)
    assert c.get("/").status_code == 200
    accts = c.get("/api/customer").json()["accounts"]
    assert [a["is_default"] for a in accts].count(True) == 1 and accts[0]["is_default"]   # UI P2: Default pill
    view = c.get("/api/customer").json()   # UI P3: suggestions need payee ids on history and usual amounts
    assert all("payee_id" in t for t in view["transactions"]) and all("usual_amount" in p for p in view["payees"])
    dev = MockDevice("BROWSER-1")
    assert c.post("/gateway/devices", json={"device_id": dev.device_id, "public_key": dev.public_key_b64()}).status_code == 200

    s = c.post("/api/sessions", json={"text": "send mum 800"}).json()
    assert s["state"] == "awaiting_confirmation"
    assert s["confirmation"][0]["amount"] == "S$800.00" and s["confirmation"][0]["amount_words"] == "Eight hundred dollars"

    r = c.post("/gateway/payments", json={"payload_canonical": s["payload_canonical"], "device_id": dev.device_id})
    assert r.status_code == 401 and r.json()["detail"]["code"] == "UNSIGNED"

    c.post(f"/api/sessions/{s['session_id']}/biometric", json={"passed": True, "device_id": dev.device_id})
    sig = dev.sign(s["payload_canonical"], True)
    r = c.post("/gateway/payments", json={"payload_canonical": s["payload_canonical"], "signature": sig, "device_id": dev.device_id})
    assert r.status_code == 200 and r.json()["accepted"]
    assert c.get(f"/api/sessions/{s['session_id']}").json()["state"] == "executed"
    assert c.get("/api/customer").json()["transactions"][0]["amount"] == 800

    for kind, code in (("unsigned", "UNSIGNED"), ("tampered", "BAD_SIGNATURE"), ("replay", "REPLAY")):
        out = c.post("/api/demo/attack", json={"kind": kind}).json()
        assert out["accepted"] is False and out["code"] == code
    assert c.get("/api/audit").json()["chain"]["ok"]
