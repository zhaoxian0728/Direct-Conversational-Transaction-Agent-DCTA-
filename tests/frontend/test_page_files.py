"""The page's three files: what each one holds, and how the server sends them."""
import importlib
import re

import pytest

from tests.helpers.page import FRONTEND, SCRIPT_TAG

FILES = {"/": "text/html", "/static/styles.css": "text/css", "/static/app.js": "text/javascript"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DCTA_PARSER", "rules")
    monkeypatch.setenv("DCTA_DB_PATH", str(tmp_path / "t.db"))
    from backend import main as app_module
    importlib.reload(app_module)
    from fastapi.testclient import TestClient
    return TestClient(app_module.app)


def test_html_holds_no_styles_or_script_of_its_own():
    html = (FRONTEND / "index.html").read_text(encoding="utf-8")
    assert "<style" not in html and re.findall(r"<script[^>]*>", html) == ['<script src="/static/app.js">']
    assert html.endswith(SCRIPT_TAG + "</body>\n</html>\n")          # last, because the script uses the elements above it


@pytest.mark.parametrize("path", FILES)
def test_each_file_is_sent_with_its_type_and_checked_for_changes(client, path):
    r = client.get(path)
    assert r.status_code == 200 and r.headers["content-type"].startswith(FILES[path])
    assert r.headers["cache-control"] == "no-cache"                  # else an old script could meet a new page
    assert r.content == (FRONTEND / ("index.html" if path == "/" else path.removeprefix("/static/"))).read_bytes()


@pytest.mark.parametrize("path", [p for p in FILES if p != "/"])
def test_an_unchanged_file_is_not_sent_again(client, path):
    r = client.get(path, headers={"If-None-Match": client.get(path).headers["etag"]})
    assert r.status_code == 304 and r.headers["cache-control"] == "no-cache"
