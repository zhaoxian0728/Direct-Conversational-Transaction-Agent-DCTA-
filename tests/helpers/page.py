"""The page as one text. The tests read the HTML, the styles and the script together, in the order the browser loads them."""
from pathlib import Path

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"
STYLES_TAG = '<link rel="stylesheet" href="/static/styles.css">\n'
SCRIPT_TAG = '<script src="/static/app.js"></script>\n'


def read_page() -> str:
    """index.html with styles.css and app.js put in where it loads them."""
    html, css, js = ((FRONTEND / name).read_text(encoding="utf-8") for name in ("index.html", "styles.css", "app.js"))
    assert html.count(STYLES_TAG) == 1 and html.count(SCRIPT_TAG) == 1
    return html.replace(STYLES_TAG, f"<style>\n{css}</style>\n").replace(SCRIPT_TAG, f"<script>\n{js}</script>\n")


HTML = read_page()
