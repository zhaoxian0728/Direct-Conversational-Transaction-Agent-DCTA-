"""paynow.mask_card(): a card number with other digits right beside it (owner, 2026-12-24). The numbers are the networks' public test cards."""
import random
import re

import pytest

from backend.pipeline.conversation import Conversation
from backend.shared import paynow
from backend.shared.paynow import luhn_ok, mask_card, mask_cards_deep, mask_deep

CARDS = {"4111 1111 1111 1111": "****1111", "5555 5555 5555 4444": "****4444", "2223 0031 2200 3222": "****3222", "3782 822463 10005": "****0005",
         "3056 930902 5904": "****5904", "6011 1111 1111 1117": "****1117", "3530 1113 3330 0000": "****0000"}
AMOUNTS = ["5", "50", "500", "5000", "50000", "1,500", "50.00", "$50"]


def old_mask(text):
    """What mask_card() did before: only a whole run of 13 to 19 digits that passes the checksum."""
    def sub(m):
        digits = re.sub(r"\D", "", m.group(0))
        return f"****{digits[-4:]}" if luhn_ok(digits) else m.group(0)
    return paynow._CARD_IN_TEXT.sub(sub, text)


@pytest.mark.parametrize("card,masked", CARDS.items())
@pytest.mark.parametrize("sep", [" ", "-", ""])
def test_a_card_beside_an_amount_is_masked_and_the_amount_stays(card, masked, sep):
    if card.startswith("3056") and sep == "":
        pytest.skip("14 digits in one piece could be a bank account: see test_what_cannot_be_told_apart")
    number = card.replace(" ", sep)
    for amount in AMOUNTS:
        for text in ("{c} {a}", "{a} {c}", "{a} {c} {a}", "pay my card {c} {a} dollars", "{a} to {c}", "{c}, {a}", "{c}"):
            assert mask_card(text.format(c=number, a=amount)) == text.format(c=masked, a=amount), (text, number, amount)


def test_digits_joined_by_dashes_and_two_cards_in_a_row():
    assert mask_card("4111-1111-1111-1111-50") == "****1111-50" and mask_card("50-4111-1111-1111-1111") == "50-****1111"
    assert mask_card("4111 1111 1111 1111 5555 5555 5555 4444 20") == "****1111 ****4444 20"
    assert mask_card("4111 1111 1111 1111 9123 4567") == "****1111 9123 4567"


def _digits(r, *groups):
    return ["".join(r.choice("0123456789") for _ in range(n)) for n in groups]


def _amount(r):
    return r.choice([str(r.randint(1, 99999)), f"{r.randint(1, 9999)}.{r.randint(0, 99):02d}", f"{r.randint(1, 99)},{r.randint(0, 999):03d}"])


def _account(r):
    shape = r.choice([(3, 3, 4), (3, 5, 1), (3, 6, 1), (3, 3, 3), (4, 4, 2), (4, 4, 4), (4, 4, 4, 2), (8,), (10,), (12,), (13,), (14,)])
    return r.choice([" ", "-", ""]).join(_digits(r, *shape))


def _phone(r):
    a, b = _digits(r, 3, 4)
    return r.choice(["", "+65 "]) + r.choice("896") + a + r.choice([" ", ""]) + b


def _uen(r):
    return r.choice([_digits(r, 8)[0] + "W", "20" + _digits(r, 7)[0] + "K", "T09LL" + _digits(r, 4)[0] + "B"])


@pytest.mark.parametrize("make", [_account, _phone, _uen, _amount])
def test_what_is_not_a_card_is_treated_exactly_as_before(make):
    r = random.Random(20261224)
    for _ in range(3000):
        thing = make(r)
        for text in (f"{thing} {_amount(r)}", f"{_amount(r)} {thing}"):
            assert mask_card(text) == old_mask(text), text


@pytest.mark.parametrize("text", ["123-456-7890 5000", "5000 123-456-7890", "9123 4567 5000", "+65 9123 4567 50.00", "201912345K 5000", "53348812W 1200",
                                  "5000 2000", "1,500 2,000.50", "5000 5460 3119 2471 8185.54", "98262 6462-7077-8671 1000",
                                  "4111 1111 1111 1112 50", "9111 1111 1111 1111 50"])
def test_left_alone(text):
    assert mask_card(text) == text


@pytest.mark.parametrize("text,masked", [
    ("4111 1111 1111 1111 110", "****1110"),               # 16 digits and an amount, or a card of 19 digits: all masked, as before
    ("5104 4111 1111 1111 1111", "****1111"),              # an amount and a card, or a card and four more digits: all masked
    ("50 4083 2222 8255 3517", None),                      # a card, or an account of 12 digits and an amount
    ("41111111 11111111 50", "41111111 11111111 50"), ("4111111111111111" + "50", "411111111111111150"),
    ("30569309025904 50", "30569309025904 50"), ("4222222222222 50", "4222222222222 50")])       # left alone, as before
def test_what_cannot_be_told_apart(text, masked):
    """Settled by the owner (docs/10, 2026-12-24)."""
    if masked is None:
        last = next(f"{x}" for x in range(3510, 3520) if luhn_ok(f"408322228255{x}"))
        text, masked = f"50 4083 2222 8255 {last}", f"50 ****{last}"
    assert mask_card(text) == masked


def test_every_place_that_uses_it():
    said = "pay my card 4111 1111 1111 1111 50"
    c = Conversation()
    c.add_request(said)
    assert c.said[0].text == "pay my card ****1111 50"
    assert mask_deep({"t": [said]}) == mask_cards_deep({"t": [said]}) == {"t": ["pay my card ****1111 50"]}
    ids = "id 550e8400-e29b-41d4-a716-446655440000 x4111111111111111 4111111111111111abc"
    assert mask_card(ids) == ids
