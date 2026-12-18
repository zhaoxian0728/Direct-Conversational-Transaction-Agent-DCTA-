"""UI P1: the page shell (logo, favicons, play-money strip, side nav and views). Page-text checks, offline."""
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "static" / "index.html"
HTML = PAGE.read_text(encoding="utf-8")
BANNER = "Demo, play money. Not a bank and not affiliated with any bank."
VIEWS = ["overview", "pay", "payees", "cards", "transactions", "audit"]


class Tags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags: list[tuple[str, dict]] = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


@pytest.fixture(scope="module")
def tags():
    t = Tags()
    t.feed(HTML)
    return t.tags


def _static(href: str) -> Path:
    assert href.startswith("/static/"), href
    return ROOT / "static" / href.removeprefix("/static/")


def test_favicon_links_point_at_files_that_exist(tags):
    links = [a for t, a in tags if t == "link" and a.get("rel") in ("icon", "apple-touch-icon")]
    hrefs = {a["href"] for a in links}
    assert hrefs == {"/static/favicon.svg", "/static/favicon.ico", "/static/apple-touch-icon.png"}
    assert all(_static(h).is_file() for h in hrefs)
    assert 'href="data:,"' not in HTML


def test_logo_slot_shows_the_logo_file(tags):
    slot = [a for t, a in tags if a.get("id") == "logoSlot"]
    assert len(slot) == 1
    imgs = [a for t, a in tags if t == "img" and a.get("src") == "/static/logo.svg"]
    assert len(imgs) == 1 and imgs[0]["alt"] == "VoicePay demo" and imgs[0]["height"] == "32"
    assert _static("/static/logo.svg").is_file() and _static("/static/logo-on-dark.svg").is_file()


def test_play_money_notice_has_the_decided_wording_once():
    assert HTML.count(BANNER) == 1
    assert 'class="banner"' in HTML


@pytest.mark.parametrize("word", ["DBS", "POSB", "digibank"])
def test_no_real_bank_names(word):
    assert not re.search(rf"\b{word}\b", HTML, re.I)


def test_no_red_brand_colour():
    # DBS-style reds; status red (--bad #991B1B) is allowed for frozen/blocked only.
    for red in ("#E31837", "#ED1C24", "#FF0000", "#D71920", "#EE2E24"):
        assert red.lower() not in HTML.lower()


def test_nav_lists_every_view_with_a_section(tags):
    nav = [a["data-view"] for t, a in tags if t == "a" and "data-view" in a]
    assert nav == VIEWS
    sections = {a["id"] for t, a in tags if t == "section" and a.get("id", "").startswith("view-")}
    assert sections == {f"view-{v}" for v in VIEWS}


@pytest.mark.parametrize("el_id", ["logoutBtn", "inspectBtn", "who", "whoName", "whoSub", "whoAv",
                                   "payees", "allTxns", "greeting", "today", "headCancel", "progressStrip"])
def test_elements_the_script_uses_exist_once(tags, el_id):
    assert [a.get("id") for _, a in tags].count(el_id) == 1


def test_no_form_based_payment_pages(tags):
    forms = [a.get("id") for t, a in tags if t == "form"]
    assert forms == ["composer"]


def _section(view: str) -> str:
    start = HTML.index(f'<section class="view')
    start = HTML.index(f'id="view-{view}"', start)
    return HTML[start:HTML.index("</section>", start)]


def test_pay_and_transfer_rows_only_prefill_the_assistant():
    t = Tags()
    t.feed(_section("pay"))
    rows = [a for tag, a in t.tags if tag == "button" and "lrow" in a.get("class", "")]
    assert len(rows) == 4 and all(a.get("data-prefill") for a in rows)
    assert all(a.get("type") == "button" for a in rows)


def test_no_shadows_on_cards():
    assert "--shadow:none" in HTML


def test_every_shown_amount_has_the_currency_prefix():
    # UI P1 tokens: "S$" on all amounts. Raw money(...) only inside sgd() or right after an explicit prefix.
    for m in re.finditer(r"\$\{money\(|\+ money\(", HTML):
        before = HTML[max(0, m.start() - 60):m.start()]
        assert before.endswith(('"S$ " ', "S$ ", ': d.currency)} ', "<small>S$</small>")), before
