# ABOUTME: Hermetic tests for mcmaster_search on slow, blocked, unmatched and single-product pages (no Chrome).
# ABOUTME: An empty result must say why it is empty, and a part number as the query must return that part.

import asyncio
import json
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import browser as browser_mod  # noqa: E402
import server  # noqa: E402
from browser import McMasterBrowser  # noqa: E402

GENERIC = "<title>McMaster-Carr</title>"        # while loading, and for a query that matches nothing
TILES = "<title>valves | McMaster-Carr</title>"
BLOCKED = "<title>valves | McMaster-Carr</title><p>Log in to view</p>"
PRODUCT = ('<title>Brass Valve | McMaster-Carr</title><table class="_product-detail-spec-table_x"></table>'
           '<a class="_outerContainer_x" href="/valves/">Other valves of this kind</a>')


def listing(n):
    links = "".join(f'<a href="/{1000 + i}K1/">Ball valve number {i}</a>' for i in range(n))
    return f"<title>ball valves | McMaster-Carr</title>{links}"


class FakePage:
    """A page whose HTML changes with the fake clock: [(from_second, html), ...]. A tile click opens `after_click`."""

    def __init__(self, timeline, url=None, after_click=None):
        self.now, self.timeline, self.url, self.after_click = 0.0, timeline, url, after_click
        self.clicks = 0

    def open(self, url):
        self.now = 0.0
        self.url = self.url or url

    def get_current_url(self):
        return self.url

    def get_page_source(self):
        return [html for start, html in self.timeline if start <= self.now][-1]

    def find_elements(self, selector):
        def click():
            self.clicks += 1
            if self.after_click:
                self.timeline = [(self.now + start, html) for start, html in self.after_click]
        return [types.SimpleNamespace(get_attribute=lambda name: "", click=click)]


@pytest.fixture
def search(monkeypatch):
    """Run the mcmaster_search tool on a fake page; returns (parsed answer, page)."""
    def run(query, timeline, **kwargs):
        page = FakePage(timeline, **kwargs)

        def sleep(s):
            page.now += s

        monkeypatch.setattr(browser_mod, "time", types.SimpleNamespace(sleep=sleep, monotonic=lambda: page.now))
        b = McMasterBrowser.__new__(McMasterBrowser)
        b._sb = page
        monkeypatch.setattr(server, "_with_browser", lambda action: action(b))
        return json.loads(asyncio.run(server.mcmaster_search(query))), page
    return run


@pytest.mark.parametrize("url", ["https://www.mcmaster.com/47865K23/", "https://www.mcmaster.com/47865k23?s=x"])
def test_part_number_query_returns_that_part(search, url):
    answer, page = search("47865k23", [(0, PRODUCT)], url=url)
    assert answer["results"] == [
        {"part_number": "47865K23", "name": "Brass Valve", "url": "https://www.mcmaster.com/47865K23"}]
    assert page.clicks == 0         # nothing on a product page is a category tile


def test_slow_results_page_is_waited_for(search):
    answer, _ = search("ball valve", [(0, GENERIC), (8, listing(25))])
    assert answer["count"] == 25 and answer["page_title"] == "ball valves"


def test_half_rendered_list_is_not_returned(search):
    answer, _ = search("ball valve", [(0, GENERIC), (2.8, listing(22)), (3.4, listing(40))])
    assert answer["count"] == 40


def test_slow_category_page_is_waited_for_after_the_click(search):
    answer, page = search("valve", [(0, TILES)], after_click=[(0, TILES), (4, listing(30))])
    assert answer["count"] == 30 and page.clicks == 1


@pytest.mark.parametrize("html, message", [
    (GENERIC, "did not load"), (BLOCKED, "login"), (TILES, "categories without part numbers")])
def test_empty_result_says_why(search, html, message):
    answer, page = search("valve", [(0, html)])
    assert answer["results"] == [] and message in answer["note"]
    assert page.now < 40


def test_page_title_shows_what_mcmaster_searched_for(search):
    answer, _ = search("zzqxv widget", [(0, listing(25).replace("ball valves", "sensors"))])
    assert answer["page_title"] == "sensors"
