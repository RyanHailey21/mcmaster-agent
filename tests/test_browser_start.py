# ABOUTME: Hermetic tests for starting browsers side by side in several threads and server processes (no Chrome).
# ABOUTME: Two servers that started Chrome in the same instant drove one Chrome and read each other's pages.

import re
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import browser as browser_mod  # noqa: E402
from browser import McMasterBrowser  # noqa: E402

# A server process with a stand-in for SeleniumBase that takes a while to start and logs when.
SERVER = """
import sys, time, types
from pathlib import Path
repo, home, tag = sys.argv[1:]
sys.path.insert(0, repo)
class SB:
    def __init__(self, **kw): pass
    def __enter__(self):
        t = time.time(); time.sleep(0.6)
        print(t, time.time(), flush=True)
        return types.SimpleNamespace()
sys.modules["seleniumbase"] = types.SimpleNamespace(SB=SB)
Path.home = classmethod(lambda cls: Path(home))
import browser
b = browser.McMasterBrowser(profile_dir=str(Path(home) / tag))
(Path(home) / (tag + ".ready")).touch()
while not (Path(home) / "go").exists(): time.sleep(0.005)
b.start()
"""


@pytest.fixture
def started(monkeypatch, tmp_path):
    """Starts browsers on a fake SeleniumBase; returns the keyword arguments each one was given."""
    calls = []

    class SB:
        def __init__(self, **kw):
            calls.append(kw)

        def __enter__(self):
            return types.SimpleNamespace()

    monkeypatch.setitem(sys.modules, "seleniumbase", types.SimpleNamespace(SB=SB))
    turn = getattr(browser_mod, "_start_turn", None)
    if turn:
        monkeypatch.setattr(browser_mod, "_start_turn", lambda: turn(tmp_path))
    return calls


def port_of(kwargs):
    match = re.fullmatch(r"--remote-debugging-port=(\d+)", kwargs.get("chromium_arg") or "")
    return int(match.group(1)) if match else None


@pytest.mark.parametrize("headless", [False, True])
def test_every_browser_gets_its_own_debugging_port(started, tmp_path, headless):
    for n in range(3):
        McMasterBrowser(headless=headless, profile_dir=str(tmp_path / str(n))).start()
    ports = [port_of(kw) for kw in started]
    assert None not in ports and 9222 not in ports and len(set(ports)) == 3
    assert all(kw.get("headless2", False) is headless for kw in started)


def test_server_processes_start_their_browsers_one_at_a_time(tmp_path):
    servers = [subprocess.Popen([sys.executable, "-c", SERVER, str(REPO), str(tmp_path), f"s{n}"],
                                stdout=subprocess.PIPE, text=True) for n in range(3)]
    try:
        deadline = time.monotonic() + 30
        while len(list(tmp_path.glob("*.ready"))) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        (tmp_path / "go").touch()
        spans = sorted(tuple(map(float, s.communicate(timeout=30)[0].split())) for s in servers)
    finally:
        for s in servers:
            s.kill()
    assert len(spans) == 3 and all(len(span) == 2 for span in spans)
    assert all(end <= begin for (_, end), (begin, _) in zip(spans, spans[1:]))


def test_a_failed_start_lets_the_next_one_in(started, tmp_path, monkeypatch):
    def broken(self):
        raise RuntimeError("chrome not reachable")

    sb = sys.modules["seleniumbase"].SB
    monkeypatch.setattr(sb, "__enter__", broken)
    with pytest.raises(RuntimeError):
        McMasterBrowser(profile_dir=str(tmp_path / "a")).start()
    monkeypatch.setattr(sb, "__enter__", lambda self: types.SimpleNamespace())
    t = threading.Thread(target=McMasterBrowser(profile_dir=str(tmp_path / "b")).start, daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive() and len(started) == 2


def test_a_server_stuck_in_its_start_does_not_block_the_others_for_ever(started, tmp_path, monkeypatch):
    monkeypatch.setattr(browser_mod, "START_LOCK_TIMEOUT_S", 0.3, raising=False)
    with open(tmp_path / "start.lock", "a+") as stuck:
        assert browser_mod._try_lock(stuck)
        McMasterBrowser(profile_dir=str(tmp_path / "a")).start()
    assert len(started) == 1 and port_of(started[0])
