# ABOUTME: Hermetic tests for mcmaster_download_cad: format choice, wrong or locked files, login prompt (no Chrome).
# ABOUTME: The fake page has McMaster's menu structure; its option names are examples, not a record of the live site.

import json
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import browser as browser_mod  # noqa: E402
from browser import McMasterBrowser  # noqa: E402

MENU = ["2-D DWG", "2-D DXF", "2-D PDF", "3-D IGES", "3-D PDF", "3-D Solidworks", "3-D STEP"]
EXTENSIONS = {"STEP": ".STEP", "Solidworks": ".SLDPRT", "PDF": ".PDF", "DWG": ".DWG", "DXF": ".DXF", "IGES": ".IGS"}


class FakeSite:
    """Clicks a menu entry by its CSS selector and 'downloads' a file of the chosen format."""

    def __init__(self, menu=MENU, readable=True, sends=None, after_click="<title>Screw | McMaster-Carr</title>"):
        self.now, self.menu, self.readable, self.sends, self.after_click = 0.0, menu, readable, sends, after_click
        self.chosen, self.folder = None, None
        self.cdp = types.SimpleNamespace(evaluate=self.evaluate, click=self.click,
                                         get_page_source=lambda: self.after_click, set_download_path=self.set_path)

    def activate_cdp_mode(self, url):
        pass

    def set_path(self, folder):
        self.folder = Path(folder)

    def evaluate(self, js):
        if "Select CAD file type" in js:
            return True
        return json.dumps(["nav-home", *self.menu]) if self.readable else None

    def click(self, selector):
        if selector.startswith("li["):
            value = selector.split('"')[1]
            fold = str.lower if selector.endswith(" i]") else str
            hits = [m for m in self.menu if (fold(value) in fold(m) if "*=" in selector else value == m)]
            if not hits:
                raise RuntimeError(f"{selector} not found")
            self.chosen = hits[0]
        elif "downloadButton" in selector and self.sends != "":
            name = self.sends or "91290A115_Screw" + EXTENSIONS[self.chosen.split()[-1]]
            (self.folder / name).write_text(f"new {self.chosen}")


@pytest.fixture
def download(monkeypatch, tmp_path):
    def run(site, file_format="3-D STEP", browser=None):
        monkeypatch.setattr(browser_mod, "time", types.SimpleNamespace(
            sleep=lambda s: setattr(site, "now", site.now + s), monotonic=lambda: site.now, time=lambda: site.now))
        b = browser or McMasterBrowser.__new__(McMasterBrowser)
        b._sb = site
        return b.download_cad("91290A115", file_format, str(tmp_path))
    return run


@pytest.mark.parametrize("asked, chosen", [
    ("3-D STEP", "3-D STEP"), ("stp", "3-D STEP"), ("3-D SolidWorks", "3-D Solidworks"), ("sldprt", "3-D Solidworks"),
    ("3-D PDF", "3-D PDF"), ("3d pdf", "3-D PDF"), ("2-D PDF", "2-D PDF"), ("pdf", "2-D PDF"), ("DXF", "2-D DXF")])
@pytest.mark.parametrize("readable", [True, False])
def test_the_requested_format_is_the_one_selected(download, asked, chosen, readable):
    site = FakeSite(readable=readable)
    result = download(site, asked)
    assert result["success"] and site.chosen == chosen
    assert Path(result["file_path"]).read_text() == f"new {chosen}"
    assert "warning" not in result


@pytest.mark.parametrize("asked", ["3-D SAT", "3-D DWG", "Rhino"])
def test_a_format_the_part_does_not_have_lists_those_it_has(download, tmp_path, asked):
    result = download(FakeSite(), asked)
    assert result["success"] is False and result["available_formats"] == MENU
    assert list(tmp_path.iterdir()) == []


def test_a_file_of_another_type_is_not_passed_off_as_the_requested_one(download):
    result = download(FakeSite(sends="91290A115_Screw.DWG"), "3-D STEP")
    assert "3-D STEP" in result["warning"] and ".DWG" in result["warning"]


@pytest.mark.parametrize("html, message", [("<p>Log in to view</p>", "login"), ("<p>x</p>", "timed out")])
def test_no_file_says_whether_a_login_is_asked(download, tmp_path, html, message):
    result = download(FakeSite(sends="", after_click=html))
    assert result["success"] is False and message in result["error"]
    assert list(tmp_path.iterdir()) == []


def test_an_earlier_copy_is_replaced(download, tmp_path):
    (tmp_path / "91290A115_Screw.STEP").write_text("old")
    download(FakeSite())
    assert [f.read_text() for f in tmp_path.iterdir()] == ["new 3-D STEP"]


def test_a_copy_open_in_a_cad_program_does_not_lose_the_download(download, tmp_path, monkeypatch):
    locked = tmp_path / "91290A115_Screw.STEP"
    locked.write_text("old")
    replace = browser_mod.os.replace

    def windows_replace(source, target):
        if Path(target) == locked:
            raise PermissionError(13, "Access is denied")
        replace(source, target)

    monkeypatch.setattr(browser_mod.os, "replace", windows_replace)
    result = download(FakeSite())
    assert result["success"] and result["file_name"] == "91290A115_Screw (2).STEP"
    assert locked.read_text() == "old" and len(list(tmp_path.iterdir())) == 2      # no partial file left behind


def test_chrome_recreating_its_download_folder_leaves_nothing_behind(download, tmp_path):
    """Seconds after a download Chrome makes the deleted folder again and writes a downloads.htm into it."""
    folders = []

    class Site(FakeSite):
        def set_path(self, folder):
            for earlier in folders:
                earlier.mkdir(exist_ok=True)
                (earlier / "downloads.htm").write_text("Chrome's")
            super().set_path(folder)
            folders.append(self.folder)

    browser = McMasterBrowser.__new__(McMasterBrowser)
    for _ in range(2):
        download(Site(), browser=browser)
    assert [f.name for f in tmp_path.iterdir()] == ["91290A115_Screw.STEP"]
    folders[-1].mkdir()
    assert folders[-1].parent != tmp_path
    browser._sb, browser._claimed_slot = None, False
    browser.stop()
    assert len(folders) == 2 and not any(f.exists() for f in folders)
