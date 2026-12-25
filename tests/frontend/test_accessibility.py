"""Accessibility (contrast, focus, live regions) and loading / empty / error states. Page text, offline."""
import re

import pytest

from tests.frontend.test_page_layout import HTML

ROOT_CSS = re.search(r":root \{(.*?)\}", HTML, re.S).group(1)
VARS = dict(re.findall(r"--([\w-]+):\s*(#[0-9A-Fa-f]{6})", ROOT_CSS))


def _lum(hex_: str) -> float:
    c = [int(hex_.lstrip("#")[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    c = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in c]
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


def ratio(a: str, b: str) -> float:
    la, lb = _lum(a), _lum(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def v(name: str) -> str:
    return "#FFFFFF" if name == "white" else VARS[name]


# text colour on background, as used by the page
@pytest.mark.parametrize("fg, bg", [
    ("muted", "white"), ("muted", "panel"), ("muted", "main"), ("ink", "white"), ("ink", "panel"),
    ("faint-text", "white"), ("faint-text", "panel"),
    ("white", "primary-dark"), ("white", "primary-hover"), ("primary-dark", "white"), ("primary-dark", "tint"),
    ("primary-dark", "panel"), ("warn", "warn-bg"), ("warn", "white"), ("strip-ink", "warn-bg"),
    ("ok", "white"), ("ok", "ok-bg"), ("bad", "bad-bg"), ("bad", "white"),
])
def test_text_contrast_is_at_least_4_5(fg, bg):
    assert ratio(v(fg), v(bg)) >= 4.5, (fg, bg, round(ratio(v(fg), v(bg)), 2))


def test_brand_blue_is_only_used_where_it_is_not_text():
    allowed_bg = {".acct.def::before", ".mic", ".listen .core", ".switch input:checked"}
    allowed_fg = {".lrow.act .ic", ".ahead .aic"}
    rules = re.findall(r"([^{}\n]+)\{([^}]*)\}", HTML)
    for sel, body in rules:
        sel = sel.strip()
        if re.search(r"background:var\(--primary\)", body):
            assert sel in allowed_bg, sel
        if re.search(r"(?<![-\w])color:var\(--primary\)", body):
            assert sel in allowed_fg, sel


def test_grey_labels_use_the_darker_faint_text():
    for sel in (".grp", ".sidenav .h"):
        body = re.search(re.escape(sel) + r" \{([^}]*)\}", HTML).group(1)
        assert "color:var(--faint-text)" in body, sel


def test_visible_focus_ring_and_no_bare_outline_none():
    assert ":focus-visible { outline:2px solid var(--primary-dark); outline-offset:2px; }" in HTML
    for m in re.finditer(r"([^{}\n]+)\{[^}]*outline:none[^}]*\}", HTML):
        sel = m.group(1).strip()
        if ":focus-visible" in sel:
            continue   # an override that hands over to the element's :focus style
        for part in sel.split(","):
            assert re.search(re.escape(part.strip()) + r":focus\b", HTML), part


def test_live_regions():
    assert re.search(r'<div id="chat" role="log" aria-live="polite"', HTML)
    assert re.search(r'id="toast" role="status"', HTML)


@pytest.mark.parametrize("el_id", ["accounts", "recent", "payees", "allTxns", "cards"])
def test_loading_containers_start_busy_and_get_skeletons(el_id):
    assert re.search(rf'id="{el_id}" aria-busy="true"', HTML)
    assert f'"#{el_id}"' in re.search(r"const LOADING = \[(.*?)\];", HTML).group(1)


def test_skeletons_shown_before_loading_and_respect_reduced_motion():
    assert HTML.index("showSkeletons();\n") < HTML.index("async function loadCustomer()")
    assert "@media (prefers-reduced-motion: reduce) { .sk { animation:none; } }" in HTML
    assert "linear-gradient" not in HTML


def test_load_paths_have_error_states_with_retry():
    load = HTML[HTML.index("async function loadCustomer()"):HTML.index("/* ---------- Audit trail page")]
    assert "showLoadError(); throw e;" in load
    audit = HTML[HTML.index("async function loadAudit()"):HTML.index("function sgTime(")]
    assert audit.count('errorState(') == 2 and 'emptyState("check", "No requests yet"' in audit
    assert 'data-retry="${esc(retry)}"' in HTML


def test_empty_state_actions_only_prefill():
    f = HTML[HTML.index("function emptyState("):HTML.index("const NO_PAYMENTS")]
    assert 'data-prefill="${esc(action.prefill)}"' in f and "send(" not in f and "api(" not in f


def test_confirm_modal_cancel_returns_to_idle():
    h = HTML[HTML.index("async function cancelPayment()"):HTML.index("/* ---------- biometric: 3 tries")]
    assert "/cancel" in h and "startAgain();" in h and "render(" not in h


def test_one_money_format_in_the_page():
    assert '"S$ "' not in HTML and "S$ $" not in HTML and not re.search(r"SGD \d", HTML)
    assert 'const sgd = (n) => "S$" + money(n);' in HTML
