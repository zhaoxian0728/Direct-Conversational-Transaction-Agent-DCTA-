"""UI P2: Overview (three account cards, grouped Recent transactions, Quick actions). Page-text checks, offline."""
import re

import pytest

from tests.test_p1_shell import HTML, Tags, _section

OVERVIEW = _section("overview")


@pytest.fixture(scope="module")
def tags():
    t = Tags()
    t.feed(OVERVIEW)
    return t.tags


@pytest.mark.parametrize("el_id", ["accounts", "recent", "quick", "hideBal", "today", "greeting"])
def test_overview_elements_exist_once(el_id):
    assert HTML.count(f'id="{el_id}"') == 1
    assert f'id="{el_id}"' in OVERVIEW


def test_one_twelve_column_grid_with_spans():
    assert re.search(r"\.ogrid \{[^}]*grid-template-columns:repeat\(12, 1fr\)[^}]*gap:var\(--gap\)", HTML)
    assert "--gap:24px" in HTML
    assert re.search(r"\.acct \{[^}]*grid-column:span 4;[^}]*height:148px", HTML)
    assert ".opanel.wide { grid-column:span 8; }" in HTML and ".opanel.narrow { grid-column:span 4; }" in HTML


def test_panels_share_header_row_and_group_heights():
    assert re.search(r"\.phead \{[^}]*height:56px", HTML)
    assert re.search(r"\.lrow \{[^}]*min-height:56px", HTML)
    assert re.search(r"\.grp \{[^}]*height:28px", HTML)


def test_quick_actions_only_prefill_the_assistant(tags):
    rows = [a for t, a in tags if t == "button" and "lrow" in a.get("class", "")]
    assert [a["data-prefill"] for a in rows] == ["Transfer ", "PayNow ", "Pay my ", "Add a new payee "]
    assert all(a.get("type") == "button" for a in rows)
    assert "Nothing moves without you." in OVERVIEW


def test_card_actions_are_prefill_buttons_not_payments():
    # Transfer / Pay on the account cards are drawn by script; they carry data-prefill only.
    assert 'class="tact" data-prefill="${esc(prefill)}"' in HTML
    assert 'prefill: "Pay my credit card "' in HTML


def test_prefill_handler_is_delegated_and_only_fills_the_box():
    m = re.search(r'document\.addEventListener\("click", \(e\) => \{(.*?)\n\}\);', HTML, re.S)
    assert m and 'closest("[data-prefill]")' in m.group(1)
    assert "fetch" not in m.group(1) and "api(" not in m.group(1)


def test_old_overview_and_grid_overlay_are_gone():
    for gone in ('id="txns"', "btnrow", "gridov", "gridhl", "drawGridOverlay", "grid=1", 'get("grid")'):
        assert gone not in HTML, gone


NAV = HTML[HTML.index('<nav class="sidenav"'):HTML.index("</nav>")]
OVERVIEW_CSS = HTML[HTML.index("/* ---------- Overview (UI P2)"):HTML.index("/* Hide balances (UI P2)")]


@pytest.mark.parametrize("item", ['type="search"', "Regular payments", "Limits", "linear-gradient", "Notifications",
                                  "box-shadow", "filter"])
def test_do_not_add_list(item):
    # proposal v2 "Removed" list: no search, bell, Regular payments panel, Limits nav, gradient hero, filter pills
    for part in (OVERVIEW, NAV, OVERVIEW_CSS):
        assert item not in part
    assert 'type="search"' not in HTML


def _enclosing_function(pos: int) -> str:
    return re.findall(r"function (\w+)\(", HTML[:pos])[-1]


def test_hide_balances_only_masks_overview_transactions_and_cards():
    assert "body.hidebal .hb .v { display:none; }" in HTML
    assert HTML.count('class="hb"') == 1   # only inside hidable()
    users = {_enclosing_function(m.start()) for m in re.finditer(r"hidable\(", HTML)}
    assert users == {"drawAllTxns", "bigAmount", "drawRecent", "drawCards"}   # drawCards: UI P3 Cards page


def test_side_nav_becomes_an_icon_rail_below_1440px(tags):
    m = re.search(r"@media \(min-width:600px\) and \(max-width:1439px\) \{(.*?)\n  \}", HTML, re.S)
    assert m and ".layout { grid-template-columns:72px minmax(0,1fr) 384px; }" in m.group(1)
    # labels are hidden in the rail, so every nav link carries its name as a tooltip and accessible name
    t = Tags()
    t.feed(NAV)
    links = [a for tag, a in t.tags if tag == "a" and "data-view" in a]
    assert links and all(a.get("title") and a.get("aria-label") == a.get("title") for a in links)
