# ABOUTME: Hermetic tests for reading product pages that load slowly, are blocked, or do not exist (no Chrome).
# ABOUTME: Also covers URL escaping of search queries and part numbers.

import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import browser as browser_mod  # noqa: E402
import server  # noqa: E402
from browser import McMasterBrowser  # noqa: E402

LOADING = "<title>McMaster-Carr</title>"        # also what McMaster shows for an unknown part number
BLOCKED = "<title>Ball Valve | McMaster-Carr</title><p>Log in to view</p>"
NO_SPECS = "<title>Ball Valve | McMaster-Carr</title>"


def product_page(rows):
    body = "".join(
        f'<tr class="_product-detail-spec-table-row_x"><td class="_tableCell_x">{k}</td>'
        f'<td class="_tableCell_x">{v}</td></tr>' for k, v in rows)
    return f'<title>Ball Valve | McMaster-Carr</title><table class="_product-detail-spec-table_x">{body}</table>'


FULL = product_page([("Material", "Brass"), ("Length", "10 mm")])


class FakePage:
    """A page whose content changes with the fake clock: [(from_second, html, has_cad_button), ...]."""

    def __init__(self, *timeline):
        self.now = 0.0
        self.timeline = timeline
        self.cdp = types.SimpleNamespace(
            evaluate=lambda js: self._current()[2], get_page_source=self.get_page_source, click=self._click)

    def _current(self):
        return [t for t in self.timeline if t[0] <= self.now][-1]

    def _click(self, selector):
        raise RuntimeError("clicked")

    def get_page_source(self):
        return self._current()[1]

    def open(self, url):
        self.now = 0.0

    activate_cdp_mode = open


@pytest.fixture
def open_page(monkeypatch):
    def make(*timeline):
        page = FakePage(*timeline)

        def sleep(s):
            page.now += s

        monkeypatch.setattr(browser_mod, "time", types.SimpleNamespace(
            sleep=sleep, monotonic=lambda: page.now, time=lambda: page.now))
        b = McMasterBrowser.__new__(McMasterBrowser)
        b._sb, b.headless, b._logged_in = page, False, True
        b._get_credentials = lambda: (_ for _ in ()).throw(RuntimeError("no credentials"))
        return b, page
    return make


def test_slow_product_page_is_waited_for(open_page):
    b, _ = open_page((0, LOADING, False), (7, FULL, False))
    product = b.get_product("47865K23")
    assert product.specs == {"Material": "Brass", "Length": "10 mm"}
    assert product.name == "Ball Valve" and product.warning is None


def test_half_rendered_spec_table_is_not_returned(open_page):
    b, _ = open_page((0, LOADING, False), (3, product_page([("Material", "Brass")]), False), (3.4, FULL, False))
    assert len(b.get_product("47865K23").specs) == 2


@pytest.mark.parametrize("html, message", [(LOADING, "does not exist"), (BLOCKED, "login")])
def test_unreadable_page_is_an_error_not_an_empty_product(open_page, html, message):
    b, page = open_page((0, html, False))
    with pytest.raises(RuntimeError, match=message):
        b.get_product("99999Z999")
    assert page.now < 40


def test_page_without_spec_table_carries_a_warning(open_page):
    b, _ = open_page((0, NO_SPECS, False))
    product = b.get_product("47865K23")
    assert product.name == "Ball Valve"
    assert "no spec table" in server.format_product(product)


def test_late_cad_button_is_found(open_page, tmp_path):
    b, _ = open_page((0, LOADING, False), (5, FULL, False), (8, FULL, True))
    # The fake refuses the click, so reaching the dropdown proves that the button was found.
    assert "CAD format dropdown" in b.download_cad("47865K23", output_dir=str(tmp_path))["error"]


@pytest.mark.parametrize("html, message", [
    (FULL, "No CAD model available"), (LOADING, "does not exist"), (BLOCKED, "login")])
def test_missing_cad_button_says_why(open_page, tmp_path, html, message):
    b, _ = open_page((0, html, False))
    result = b.download_cad("47865K23", output_dir=str(tmp_path))
    assert result["success"] is False and message in result["error"]


@pytest.mark.parametrize("query, path", [
    ("ball valve 3/4", "ball+valve+3/4"),
    ("#8-32 screw", "%238-32+screw"),
    ("50% glass?", "50%25+glass%3F"),
    ('1/4"-20 A+B', "1/4%22-20+A%2BB"),
])
def test_search_url_keeps_the_whole_query(query, path):
    assert McMasterBrowser.get_search_url(query) == f"https://www.mcmaster.com/{path}"


def test_part_number_cannot_change_the_url_path():
    assert McMasterBrowser.get_product_url("../a?b#c") == "https://www.mcmaster.com/..%2Fa%3Fb%23c"
