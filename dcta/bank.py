"""Mock bank data: a customer with KYC status, their accounts, saved payees, billers, cards,
a PayNow directory and the risk thresholds.

GUESS: all names, balances and directory entries are invented for the demo. The S$10,000
step-up threshold was agreed with the project owner; the other limits follow the architecture doc.
"""
from .models import Account, Payee

CUSTOMER = {
    "customer_id": "CUST-0001",
    "name": "Tan Wei Ming",
    "kyc_status": "Verified",   # Verified | Pending | Expired  - payments blocked unless Verified
    "risk_rating": "Low",       # Low | High - High means step-up on every payment
}

ACCOUNTS: list[Account] = [
    Account(account_id="A-MULTI", name="VoicePay Everyday Account", aliases=["current", "current account", "main account", "my current account", "my main account", "everyday", "everyday account", "my everyday account"],
            masked="120-45678-1", balance=28_450.00),
    Account(account_id="A-SAVE", name="VoicePay Savings Account", aliases=["savings", "my savings", "savings account", "my savings account", "voicepay savings"],
            masked="190-12345-0", balance=12_300.00),
]
DEFAULT_SOURCE = "A-MULTI"

PAYEES: list[Payee] = [
    Payee(payee_id="P-JOHN-TAN", display_name="John Tan", aliases=["john", "john tan"],
          kind="person", bank="VoicePay", account_masked="****1182", typical_amount=60, added_days_ago=400),
    Payee(payee_id="P-JOHN-LIM", display_name="John Lim", aliases=["john", "john lim"],
          kind="person", bank="Other bank", account_masked="****7730", typical_amount=2_500, added_days_ago=200),
    Payee(payee_id="P-MUM", display_name="Lee Mei Ling (Mum)", aliases=["mum", "mom", "mother", "my mum", "my mom", "mei ling"],
          kind="person", bank="VoicePay", account_masked="****0099", typical_amount=800, added_days_ago=900),
    Payee(payee_id="P-LANDLORD", display_name="Ahmad Rahman (Landlord)", aliases=["landlord", "my landlord", "ahmad", "ahmad rahman"],
          kind="person", bank="Other bank", account_masked="****5521", typical_amount=3_200, added_days_ago=0.5),
    Payee(payee_id="B-SP", display_name="SP Group", aliases=["sp", "sp group", "sp services", "utilities", "electricity", "sp bill", "utilities bill"],
          kind="biller", bank="Biller", account_masked="Acct 88-2231-4", typical_amount=120, added_days_ago=700),
    Payee(payee_id="B-SINGTEL", display_name="Singtel", aliases=["singtel", "phone bill", "mobile bill", "singtel bill"],
          kind="biller", bank="Biller", account_masked="Acct 1-77420", typical_amount=65, added_days_ago=500),
    Payee(payee_id="C-VP-VISA", display_name="VoicePay Visa Card", aliases=["credit card", "my credit card", "card", "my card", "voicepay card", "my voicepay card", "visa", "visa card"],
          kind="card", bank="VoicePay", account_masked="4119-****-****-2208", typical_amount=1_400, added_days_ago=1200),
]

# PayNow directory: proxy -> (registered display name shown to the payer, blocklisted?)
PAYNOW_DIRECTORY: dict[str, tuple[str, bool]] = {
    "91234567": ("JA**** NG", False),
    "98765432": ("SI** WE* LI", False),
    "81112222": ("QU*** PR*** RE****", True),     # mock scam-flagged recipient
    "201912345K": ("HAPPY BAKERY PTE. LTD.", False),  # UEN
}

LIMITS = {
    "step_up_single": 10_000.00,      # agreed: one S$10,000 threshold
    "step_up_daily": 10_000.00,
    "max_payments_per_10_min": 5,     # above this: rejected (rate limit)
    "new_payee_hours": 24,            # first payment to a payee added within 24h ...
    "new_payee_amount": 1_000.00,     # ... above S$1,000 needs step-up
}


def payee_by_id(payee_id: str) -> Payee:
    for p in PAYEES:
        if p.payee_id == payee_id:
            return p
    raise KeyError(payee_id)


def account_by_id(account_id: str) -> Account:
    for a in ACCOUNTS:
        if a.account_id == account_id:
            return a
    raise KeyError(account_id)
