"""Generate data/seed/history.json: ~40 past payments per customer over the last 60 days.

Fixed random seed, so every run writes the same file (a test checks this). Times are stored as
`days_ago` and turned into timestamps by `python -m backend.seed` at seed time.

Rules that keep the risk engine deterministic right after seeding:
- nothing in the last 24 h or today (Singapore day): days_ago >= 1.5
- never pays the Landlord (added 12 h ago; its first payment must stay "first")
- never pays a payee before it was added
Amounts are each payee's usual amount +/- 20%, so the "fifty or 50,000" and daily-total rules have real history.

Run from the repo root:  python data/seed/make_history.py
"""
from __future__ import annotations

import json
import random
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

SEED = 20261217
SEED_DIR = Path(__file__).resolve().parent
MIN_DAYS_AGO, MAX_DAYS_AGO = 1.5, 60.0


def _rail(p: dict) -> str:
    if p["kind"] == "biller":
        return "Bill payment"
    if p["kind"] == "card":
        return "Card payment"
    return "Internal" if p["bank"] == "VoicePay" else "FAST"


def build_history(seed_dir: Path = SEED_DIR) -> list[dict]:
    rng = random.Random(SEED)
    customers = json.loads((seed_dir / "customers.json").read_text(encoding="utf-8"))
    payees = json.loads((seed_dir / "payees.json").read_text(encoding="utf-8"))
    accounts = json.loads((seed_dir / "accounts.json").read_text(encoding="utf-8"))
    out: list[dict] = []
    for c in customers:
        cid = c["id"]
        source = next(a["id"] for a in accounts if a["customer_id"] == cid and a["is_default"])
        eligible = [p for p in payees if p["customer_id"] == cid and p["id"] != "P-LANDLORD"
                    and p["added_hours_ago"] / 24 > MAX_DAYS_AGO]
        rows = []
        for _ in range(rng.randint(36, 44)):
            p = rng.choice(eligible)
            factor = Decimal(str(round(rng.uniform(0.8, 1.2), 4)))
            amount = (Decimal(p["usual_amount"]) * factor).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            rows.append({"customer_id": cid, "source_account_id": source, "payee_id": p["id"],
                         "amount": f"{amount:.2f}", "rail": _rail(p), "reference": p.get("bill_ref"),
                         "days_ago": round(rng.uniform(MIN_DAYS_AGO, MAX_DAYS_AGO), 4)})
        rows.sort(key=lambda r: -r["days_ago"])
        for i, r in enumerate(rows, 1):
            out.append({"id": f"H-{cid[-4:]}-{i:03d}", **r})
    return out


def render(rows: list[dict]) -> str:
    """One entry per line, so diffs stay readable."""
    return "[\n" + ",\n".join("  " + json.dumps(r, sort_keys=True) for r in rows) + "\n]\n"


if __name__ == "__main__":
    rows = build_history()
    (SEED_DIR / "history.json").write_text(render(rows), encoding="utf-8", newline="\n")
    print(f"wrote {len(rows)} history rows to {SEED_DIR / 'history.json'}")
