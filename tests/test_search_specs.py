# ABOUTME: Hermetic tests for the product-table data of mcmaster_search (no Chrome).
# ABOUTME: Each part must carry its own row's size, pack and price, and a cut list must say that it is cut.

import json
import sys
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server  # noqa: E402
from browser import McMasterBrowser, PageState  # noqa: E402

LEAD = '<th class="_columnHeaderCellAboveStackPivot_x"></th>'
NONE = '<td class="_nullCell_x"><span>\u2014</span></td>'


def th(text, span=1):
    return f'<th colspan="{span}">{text}</th>'


def td(text):
    return f"<td><span>{text}</span></td>"


def part(number):
    return f'<td class="_partNumberCell_x"><a href="/{number}/?s=q"><span>{number}</span></a></td>'


def price(text):
    return f'<td class="_priceCell_x"><span>{text}</span></td>'


def pivot(text, span):
    return (f'<tr class="_stackPivotRow_x"><td colspan="{span}">{text}</td></tr>'
            '<tr><td rowspan="3000"></td></tr><tr></tr>')      # the picture cell and a spacer row


def row(*cells):
    return f'<tr class="_row_x">{"".join(cells)}</tr>'


HEADER = (
    f'<tr class="_headerRow_x">{LEAD}{th("")}{th("Head", 2)}{th("Small Pack", 3)}{th("Large Pack", 3)}</tr>'
    f'<tr class="_headerRow_x">{LEAD}{th("Lg.")}{th("Dia.")}{th("Ht.")}'
    f'{(th("Pkg.<br>Qty.") + th("") + th("Pkg.")) * 2}</tr>')
FRACTION = '<span class="_tableCellFractionStyling_x"><span>1</span><span>1/4</span></span><span>"</span>'
BODY = (
    pivot("Black-Oxide Alloy Steel", 10) + pivot("8-32", 9)
    + row(td('1/4"'), td('0.27"'), td('0.164"'), td("10"), part("91251A271"), price("$9.27"), NONE, NONE, NONE)
    + pivot("10-32", 9)
    + row(td(FRACTION), td('0.31"'), NONE, td("50"), part("91864A420"), price("5.77"),
          td("1,000"), part("91864A221"), price("80.92"))
    + pivot("18-8 Stainless Steel", 10)
    + row(td('1/2"'), td('0.31"'), td('0.19"'), NONE, NONE, NONE, td("100"), part("92196A269"), price("13.09")))


def products(body=BODY, header=HEADER, extra=""):
    html = f"<h2>Socket Head Screws</h2><table>{header}{body}</table>{extra}"
    found = McMasterBrowser.__new__(McMasterBrowser)._extract_product_list(BeautifulSoup(html, "html.parser"))
    return {p.part_number: p for p in found}


def test_part_carries_its_row():
    p = products()["91251A271"]
    assert p.specs == {"Pack": "Small Pack", "Lg.": '1/4"', "Head Dia.": '0.27"', "Head Ht.": '0.164"',
                       "Pkg. Qty.": "10", "Price, Pkg.": "$9.27"}


def test_two_parts_in_a_row_keep_their_own_pack_and_price():
    found = products()
    small, large = found["91864A420"].specs, found["91864A221"].specs
    assert (small["Pack"], small["Pkg. Qty."], small["Price, Pkg."]) == ("Small Pack", "50", "$5.77")
    assert (large["Pack"], large["Pkg. Qty."], large["Price, Pkg."]) == ("Large Pack", "1,000", "$80.92")
    assert small["Lg."] == large["Lg."] == '1 1/4"'     # not 11/4
    assert "Head Ht." not in small                      # a dash is no value


def test_name_follows_the_group_rows():
    found = products()
    assert found["91251A271"].name == "Socket Head Screws, Black-Oxide Alloy Steel, 8-32"
    assert found["91864A420"].name == "Socket Head Screws, Black-Oxide Alloy Steel, 10-32"
    assert found["92196A269"].name == "Socket Head Screws, 18-8 Stainless Steel"    # 10-32 belonged to the first group


@pytest.mark.parametrize("cells", [
    [td('0.27"'), td('0.164"'), td("10"), part("91251A271"), price("$9.27"), NONE, NONE, NONE],     # one cell short
    ['<td colspan="2">1/4"</td>', td('0.27"'), td('0.164"'), td("10"), part("91251A271"), price("$9.27"),
     NONE, NONE, NONE],
])
def test_row_that_does_not_fit_the_header_gets_no_specs(cells):
    p = products(pivot("Steel", 10) + row(*cells))["91251A271"]
    assert p.specs == {} and p.name == "Socket Head Screws, Steel"


def test_table_without_header_still_lists_its_parts():
    p = products(row(td("1"), part("91251A271")), header="")["91251A271"]
    assert p.specs == {} and p.name == "Socket Head Screws"


def test_parts_sharing_a_column_group_get_no_price():
    """Without groups that separate them, a price could be the other part's."""
    header = (f'<tr class="_headerRow_x">{LEAD}{th("")}{th("", 4)}</tr>'
              f'<tr class="_headerRow_x">{LEAD}{th("Lg.")}{th("")}{th("Each")}{th("")}{th("Each")}</tr>')
    found = products(row(td('1"'), part("91251A271"), price("$1.00"), part("91251A272"), price("2.00")), header)
    assert "Price, Each" not in found["91251A271"].specs and "Price, Each" not in found["91251A272"].specs


def test_guid_in_an_image_name_is_not_a_part():
    images = ('<img alt="Attribute" src="/img/41853bb0-1c2d-4e5f-8a9b-0c1d2e3f4a5b.png">'
              '<img alt="Ball Valve" src="/img/47865k23p3-c03a-digital.png"><img alt="Tee" src="/img/4464k48-x.png">')
    assert not {"41853BB0"} & set(products(extra=images))
    assert "4464K48" in products(extra=images)


def answer(n, **kwargs):
    links = "".join(row(td('1"'), td("a"), td("b"), td("1"), part(f"{1000 + i}K1"), price("1.00"), NONE, NONE, NONE)
                    for i in range(n))
    state = PageState("u", "screws | McMaster-Carr", "search", list(products(links).values()), "")
    return json.loads(server.format_search("screw", state, **kwargs))


def test_cut_list_says_so():
    cut = answer(88)
    assert cut["count"] == len(cut["results"]) == 50 and cut["parts_on_page"] == 88 and "max_results" in cut["note"]
    assert cut["results"][0]["specs"]["Lg."] == '1"'


def test_max_results_reaches_the_rest():
    full = answer(88, max_results=100)
    assert full["count"] == 88 and "note" not in full
    assert answer(88, max_results=5)["count"] == 5
