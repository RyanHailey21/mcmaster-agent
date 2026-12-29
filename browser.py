# ABOUTME: McMaster-Carr browser automation controller.
# ABOUTME: Uses SeleniumBase UC mode to extract product data with authentication.

import json
import os
import subprocess
import urllib.parse
import urllib.request
import time
import re
import hashlib
import shutil
import socket
import tempfile
import threading
import uuid
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from bs4 import BeautifulSoup

DEVTOOLS_TIMEOUT_S = 2.0

# McMaster renders product pages with JavaScript after the load event. Poll until the page is ready instead of
# reading it after a fixed wait: a page read too early looks like a part with no specs or no CAD model.
PAGE_TIMEOUT_S = 15.0
PAGE_POLL_S = 0.5
# The CAD button may render after the spec table; give it this long before saying the part has no CAD model.
CAD_BUTTON_GRACE_S = 5.0
# A search page fills in while it loads: read it no earlier than this, and only once two reads in a row agree.
LISTING_MIN_S = 3.0
# A titled search page without products after this long is a page of category tiles only.
LISTING_GRACE_S = 5.0


# CAD formats: words that name one in a request or in McMaster's menu, its usual dimension, its file extensions.
CAD_FORMATS = {
    "STEP": (("step", "stp"), "3-D", (".step", ".stp")),
    "SolidWorks": (("solidworks", "sldprt"), "3-D", (".sldprt", ".sldasm", ".slddrw")),
    "IGES": (("iges", "igs"), "3-D", (".iges", ".igs")),
    "SAT": (("sat", "acis"), "3-D", (".sat",)),
    "EDRW": (("edrw", "edrawings"), "3-D", (".edrw", ".eprt", ".easm")),
    "Parasolid": (("parasolid", "x_t"), "3-D", (".x_t", ".x_b")),
    "DWG": (("dwg",), "2-D", (".dwg",)),
    "DXF": (("dxf",), "2-D", (".dxf",)),
    "PDF": (("pdf",), "2-D", (".pdf",)),
}


def cad_family(text: str) -> Optional[str]:
    """The CAD_FORMATS key named in a request or a menu entry, or None."""
    low = text.lower()
    return next((k for k, (words, _, _) in CAD_FORMATS.items() if any(w in low for w in words)), None)


def cad_dimension(text: str) -> Optional[str]:
    """'2-D' or '3-D' when the text says so ('3-D PDF', '3d pdf'), or None."""
    match = re.search(r'(?<!\d)([23])[-\s]?d(?![a-z])', text, re.IGNORECASE)
    return f"{match.group(1)}-D" if match else None


def cad_target(file_format: str) -> str:
    """A requested format as McMaster writes it. A stated dimension is kept: a 3-D PDF is not a 2-D PDF."""
    family = cad_family(file_format)
    if family is None:
        return file_format.strip()
    return f"{cad_dimension(file_format) or CAD_FORMATS[family][1]} {family}"


def pick_cad_option(target: str, options: list[str]) -> Optional[str]:
    """The menu entry for a cad_target(), whatever its capitals; None when the part is not offered in that format."""
    family = cad_family(target)
    for option in options:
        if family is None:
            if target.lower() in option.lower():
                return option
        elif cad_family(option) == family and cad_dimension(option) == cad_dimension(target):
            return option
    return None


class ProductPageError(RuntimeError):
    """The page for a part number did not turn into a readable product page."""


def _debugger_address(sb) -> Optional[str]:
    """host:port of Chrome's DevTools endpoint, from the session capabilities (cached locally, no WebDriver call)."""
    try:
        return sb.driver.capabilities.get("goog:chromeOptions", {}).get("debuggerAddress") or None
    except Exception:
        return None


def _devtools_json(addr: str, path: str):
    with urllib.request.urlopen(f"http://{addr}{path}", timeout=DEVTOOLS_TIMEOUT_S) as r:
        return json.load(r)


def _devtools_browser_id(addr: Optional[str]) -> Optional[str]:
    """The running Chrome's browser id (the GUID in its webSocketDebuggerUrl), unique per Chrome process."""
    if not addr:
        return None
    try:
        return _devtools_json(addr, "/json/version").get("webSocketDebuggerUrl", "").rsplit("/", 1)[-1] or None
    except Exception:
        return None


# Default location for browser profile (persists cookies)
DEFAULT_PROFILE_DIR = Path.home() / ".mcmaster-browser"

# Chrome lets only one running instance use a profile directory. When several browsers ran on one shared profile
# (two MCP server processes, or parallel workers), every Chrome after the first handed off to the running one and
# exited, and Selenium failed with "cannot connect to chrome ... chrome not reachable". So each browser now claims
# its own profile slot, DEFAULT_PROFILE_DIR/worker-<n>, held by an OS file lock that is released automatically if
# the process dies. A slot keeps its cookies between sessions. Set MCMASTER_PROFILE_DIR to force one directory.
MAX_PROFILE_SLOTS = 32
_slot_lock = threading.Lock()
_slot_handles: dict = {}

# SeleniumBase UC mode patches the chromedriver binary at startup; starting several at once can race on it. Each
# client (Claude Code, Codex, ...) runs its own server process, so the threads' lock is joined by a file lock.
_START_LOCK = threading.Lock()
# Longer than a slow start (about 10 s, plus a chromedriver download); then start anyway rather than fail the call.
START_LOCK_TIMEOUT_S = 90.0


def _try_lock(fh) -> bool:
    fh.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def claim_profile_slot(base: Path = DEFAULT_PROFILE_DIR) -> Path:
    """Claim a free worker profile directory and hold its lock until release_profile_slot (or process exit)."""
    base.mkdir(parents=True, exist_ok=True)
    with _slot_lock:
        for n in range(MAX_PROFILE_SLOTS):
            profile = base / f"worker-{n}"
            if profile in _slot_handles:
                continue
            fh = open(base / f"worker-{n}.lock", "a+")
            if _try_lock(fh):
                _slot_handles[profile] = fh
                profile.mkdir(exist_ok=True)
                return profile
            fh.close()
    raise RuntimeError(f"All {MAX_PROFILE_SLOTS} McMaster browser profile slots under {base} are in use")


def release_profile_slot(profile: Path) -> None:
    with _slot_lock:
        fh = _slot_handles.pop(profile, None)
    if fh is not None:
        fh.close()          # closing the handle releases the lock


@contextmanager
def _start_turn(base: Path = DEFAULT_PROFILE_DIR):
    """Hold the browser start for this thread, across all server processes. The OS frees it if the process dies."""
    with _START_LOCK:
        base.mkdir(parents=True, exist_ok=True)
        with open(base / "start.lock", "a+") as fh:         # closing the handle releases the lock
            deadline = time.monotonic() + START_LOCK_TIMEOUT_S
            while not _try_lock(fh) and time.monotonic() < deadline:
                time.sleep(0.1)
            yield


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass
class PageState:
    """Current state of the browser page."""
    url: str
    title: str
    page_type: str  # 'home', 'search', 'category', 'product', 'unknown'
    products: list = field(default_factory=list)  # List of ProductSummary
    raw_html: str = ""


@dataclass
class ProductSummary:
    """Brief product info from search results."""
    part_number: str
    name: str = ""
    url: str = ""
    specs: dict = field(default_factory=dict)       # its row of the product table: size, pack, price


@dataclass
class ProductDetails:
    """Full product details."""
    part_number: str
    name: str
    url: str
    specs: dict = field(default_factory=dict)
    warning: Optional[str] = None


class McMasterBrowser:
    """Browser automation for McMaster-Carr.

    Uses SeleniumBase UC (undetected chromium) mode to access product data.
    Requires authentication for full product details.
    """

    # 1Password paths for credentials
    OP_USERNAME_PATH = "op://Private/7yhzss3x346tqnyy3l43k3uiym/username"
    OP_PASSWORD_PATH = "op://Private/7yhzss3x346tqnyy3l43k3uiym/password"

    def __init__(self, headless: bool = False, username: str = None, password: str = None,
                 profile_dir: str = None):
        # Note: headless=False by default because McMaster detects headless browsers
        self.headless = headless
        self._sb = None
        self._logged_in = False
        self._username = username
        self._password = password
        forced = profile_dir or os.environ.get("MCMASTER_PROFILE_DIR")
        self._profile_dir = Path(forced) if forced else None   # None: claim a worker slot in start()
        self._claimed_slot = False
        if self._profile_dir:
            self._profile_dir.mkdir(parents=True, exist_ok=True)

    def start(self):
        """Start the browser session."""
        if self._sb is None:
            from seleniumbase import SB
            if self._profile_dir is None:
                self._profile_dir = claim_profile_slot()
                self._claimed_slot = True
            # Use headless2 mode (newer, harder to detect) for headless operation
            # Use user_data_dir to persist cookies across sessions
            mode = {"headless2": True} if self.headless else {"headless": False}
            try:
                with _start_turn():
                    # Name the debugging port. Left to itself SeleniumBase takes 9222 whenever nothing answers there
                    # yet, so two processes starting together both took it: the second Chrome could not bind it, and
                    # its driver attached to the first Chrome. Both calls then drove one window and read each
                    # other's parts.
                    self._sb_context = SB(
                        uc=True, test=True, user_data_dir=str(self._profile_dir),
                        chromium_arg=f"--remote-debugging-port={_free_port()}", **mode
                    )
                    self._sb = self._sb_context.__enter__()
            except Exception:
                self._release_slot()
                raise
            self._devtools_addr = _debugger_address(self._sb)
            self._devtools_browser_id = _devtools_browser_id(self._devtools_addr)
        return self

    def is_alive(self) -> bool:
        """True while this browser's Chrome is running and has an open page; False once the user closed its window
        or Chrome crashed (then every call on it fails until the server restarts).

        Asks Chrome's DevTools endpoint, not WebDriver: in UC mode SeleniumBase disconnects chromedriver after
        sb.open() and for good in CDP mode, so WebDriver calls such as window_handles are refused on a healthy
        browser. The browser id from /json/version is compared with the one recorded at start, so another worker's
        Chrome that later takes the same debugging port is not mistaken for this one. When the address is unknown,
        the browser is assumed alive (the behaviour before this check).
        """
        if self._sb is None:
            return False
        addr = getattr(self, "_devtools_addr", None)
        if not addr:
            return True
        try:
            recorded = getattr(self, "_devtools_browser_id", None)
            if recorded is not None and _devtools_browser_id(addr) != recorded:
                return False
            return any(t.get("type") == "page" for t in _devtools_json(addr, "/json/list"))
        except Exception:
            return False

    def _release_slot(self):
        if self._claimed_slot and self._profile_dir is not None:
            release_profile_slot(self._profile_dir)
            self._profile_dir = None
            self._claimed_slot = False

    def _get_credentials(self) -> tuple[str, str]:
        """Get McMaster credentials from env vars, params, or 1Password."""
        username = self._username or os.environ.get("MCMASTER_USERNAME")
        password = self._password or os.environ.get("MCMASTER_PASSWORD")

        if not username or not password:
            # Try 1Password
            try:
                if not username:
                    result = subprocess.run(
                        ["op", "read", self.OP_USERNAME_PATH],
                        capture_output=True, text=True, timeout=10
                    )
                    if result.returncode == 0:
                        username = result.stdout.strip()

                if not password:
                    result = subprocess.run(
                        ["op", "read", self.OP_PASSWORD_PATH],
                        capture_output=True, text=True, timeout=10
                    )
                    if result.returncode == 0:
                        password = result.stdout.strip()
            except (subprocess.TimeoutExpired, FileNotFoundError):
                pass

        if not username or not password:
            raise RuntimeError(
                "McMaster credentials not found. Set MCMASTER_USERNAME and "
                "MCMASTER_PASSWORD environment variables, pass to constructor, "
                "or configure 1Password CLI."
            )

        return username, password

    def login(self) -> bool:
        """Log into McMaster-Carr. Returns True on success."""
        if self._logged_in:
            return True

        if not self._sb:
            self.start()

        username, password = self._get_credentials()

        # Go to McMaster home
        self._sb.open("https://www.mcmaster.com/")
        time.sleep(2)

        # Click login dropdown
        self._sb.click("text=Log in")
        time.sleep(2)

        # Fill credentials
        self._sb.type("#Email", username)
        self._sb.type("#Password", password)
        time.sleep(0.5)

        # Click login button
        self._sb.click('button[class*="_button_1pdkk"]')
        time.sleep(3)

        # Verify login succeeded by checking page state
        html = self._sb.get_page_source()
        if "Log Out" in html or "Sign Out" in html:
            self._logged_in = True
            return True

        # Check if we can access product details
        self._sb.open("https://www.mcmaster.com/47865K23")
        time.sleep(2)
        html = self._sb.get_page_source()
        if "Log in to view" not in html and "Pipe Size" in html:
            self._logged_in = True
            return True

        return False

    def ensure_logged_in(self):
        """Ensure session is ready. Login only needed for headless mode.

        With visible browser (headless=False), no login is required.
        McMaster only blocks headless browsers, not regular browser access.
        """
        if self._logged_in:
            return

        # Visible browser doesn't need login
        if not self.headless:
            self._logged_in = True
            return

        # Headless mode may need login - test access
        self._sb.open("https://www.mcmaster.com/47865K23")
        time.sleep(2)
        html = self._sb.get_page_source()
        if "Log in to view" not in html and "Pipe Size" in html:
            self._logged_in = True
            return

        # Need to login for headless
        if not self.login():
            raise RuntimeError("Failed to log into McMaster-Carr")

    def stop(self):
        """Stop the browser session."""
        if self._sb is not None:
            try:
                self._sb_context.__exit__(None, None, None)
            except Exception:
                pass
            self._sb = None
        self._release_slot()
        self._remove_staging()

    def __enter__(self):
        return self.start()

    def __exit__(self, *args):
        self.stop()

    def goto(self, url: str) -> PageState:
        """Navigate to a URL and return page state."""
        if not self._sb:
            self.start()

        self._sb.open(url)
        time.sleep(3)

        return self._analyze_page()

    def search(self, query: str, click_into_category: bool = True, max_depth: int = 2) -> PageState:
        """Perform a search and return results.

        McMaster's category pages don't show product tables directly - you need
        to click into subcategories to see actual products. If click_into_category
        is True, we'll automatically drill down to find real product listings.

        Args:
            query: Search query
            click_into_category: Auto-navigate into subcategories to find products
            max_depth: Maximum number of category levels to drill into (default 2)
        """
        if not self._sb:
            self.start()
        self._sb.open(self.get_search_url(query))
        state = self._wait_for_listing()

        # A part number, or a query that matches one part, opens that part's page: it is the result
        if state.page_type == 'product':
            state.products = self._landed_product(state)
            return state

        # Category pages show tiles but not actual products with part numbers
        # Keep drilling down until we find real product listings
        depth = 0
        while click_into_category and len(state.products) < 20 and depth < max_depth:
            clicked_state = self._click_into_product_category()
            # Stop if we didn't get more products
            if len(clicked_state.products) <= len(state.products):
                break
            state = clicked_state
            depth += 1

        return state

    def _click_into_product_category(self) -> PageState:
        """Click into a product category tile to load the product table.

        McMaster uses category tiles that need to be clicked to reveal products.
        These tiles typically have outerContainer or GridCell classes.
        """
        if not self._sb:
            return self._analyze_page()

        try:
            # Try different selectors for category tiles
            selectors = [
                '[class*="outerContainer"]',  # Category tiles
                '[class*="GridCell"] a',       # Grid cell links
                '[class*="flexTable"] a',      # Flex table links
            ]

            for selector in selectors:
                tiles = self._sb.find_elements(selector)
                if tiles:
                    # Click the first tile that looks like a category link
                    for tile in tiles[:3]:
                        try:
                            href = tile.get_attribute('href') or ''
                            # Skip if it's already a product page (has part number pattern)
                            if re.search(r'/\d{4,5}[A-Z]{1,2}\d{1,3}(?:\?|$)', href, re.IGNORECASE):
                                continue
                            tile.click()
                            return self._wait_for_listing()
                        except Exception:
                            continue
        except Exception:
            pass

        return self._analyze_page()

    def _is_blocked(self, html: str) -> bool:
        """Check if page is showing login/block message."""
        return "Log in to view" in html

    def _handle_login_prompt(self, html: str) -> str:
        """Handle login prompt if it appears on a page. Returns updated HTML."""
        if not self._is_blocked(html):
            return html

        # Try filling login form if present
        try:
            username, password = self._get_credentials()
            self._sb.type("#Email", username)
            self._sb.type("#Password", password)
            time.sleep(0.5)
            self._sb.click('button[class*="_button_1pdkk"]')
            time.sleep(5)
            return self._sb.get_page_source()
        except Exception:
            # Form not present or failed
            return html

    @staticmethod
    def _page_name(soup: BeautifulSoup) -> str:
        """Product name from the page title; empty while loading and on McMaster's generic page for unknown parts."""
        title = soup.find('title')
        name = title.get_text(strip=True).replace(" | McMaster-Carr", "") if title else ""
        return "" if name == "McMaster-Carr" else name

    def _not_a_product_error(self, part_number: str, html: str) -> ProductPageError:
        if self._is_blocked(html):
            return ProductPageError(f"McMaster-Carr asks for a login to show part {part_number}; no data was read")
        return ProductPageError(
            f"No product page for part {part_number} after {PAGE_TIMEOUT_S:g} s: "
            "the part number does not exist, or the page did not load"
        )

    def _wait_for_specs(self) -> tuple[str, dict]:
        """Poll the open page until its spec table is complete (two equal reads in a row), a login prompt shows, or
        PAGE_TIMEOUT_S passes. Returns the last HTML and specs read."""
        deadline = time.monotonic() + PAGE_TIMEOUT_S
        previous = None
        while True:
            html = self._sb.get_page_source()
            specs = self._extract_specs(BeautifulSoup(html, 'html.parser'))
            if (specs and specs == previous) or self._is_blocked(html) or time.monotonic() >= deadline:
                return html, specs
            previous = specs
            time.sleep(PAGE_POLL_S)

    def _wait_for_listing(self) -> PageState:
        """Poll the open search page until it is a product page, or its product list is complete (two equal reads in
        a row, not before LISTING_MIN_S), a login prompt shows, a titled page has shown no products for
        LISTING_GRACE_S, or PAGE_TIMEOUT_S passes. Returns the last state read; its page_type is 'home' when
        McMaster never showed a results page."""
        start = time.monotonic()
        titled_at = None
        previous = None
        while True:
            time.sleep(PAGE_POLL_S)
            state = self._analyze_page()
            now = time.monotonic()
            if state.page_type == 'product' or self._is_blocked(state.raw_html) or now - start >= PAGE_TIMEOUT_S:
                return state
            if titled_at is None and state.page_type == 'search':
                titled_at = now
            current = (state.url, [p.part_number for p in state.products])
            if state.products:
                if current == previous and now - start >= LISTING_MIN_S:
                    return state
            elif titled_at is not None and now - titled_at >= LISTING_GRACE_S:
                return state
            previous = current

    def _landed_product(self, state: PageState) -> list[ProductSummary]:
        """The product whose page a search opened; empty when the URL does not carry its part number."""
        match = re.search(r'/([1-9]\d{3,4}[A-Z]{1,2}\d{1,3})(?:[/?#]|$)', state.url, re.IGNORECASE)
        if not match:
            return []
        part_num = match.group(1).upper()
        return [ProductSummary(
            part_number=part_num,
            name=self._page_name(BeautifulSoup(state.raw_html, 'html.parser')),
            url=self.get_product_url(part_num),
        )]

    def _wait_for_cad_button(self) -> tuple[bool, str]:
        """Poll the open CDP page for the CAD format button. Returns (found, last HTML). Gives up when a loaded
        product page has shown no button for CAD_BUTTON_GRACE_S, on a login prompt, or after PAGE_TIMEOUT_S."""
        deadline = time.monotonic() + PAGE_TIMEOUT_S
        loaded_at = None
        while True:
            if self._sb.cdp.evaluate(
                """(function() {
                    return !!document.querySelector('button[aria-label="Select CAD file type"]');
                })()"""
            ):
                return True, ""
            html = self._sb.cdp.get_page_source()
            now = time.monotonic()
            if loaded_at is None and self._has_spec_table(BeautifulSoup(html, 'html.parser')):
                loaded_at = now
            if (
                self._is_blocked(html)
                or now >= deadline
                or (loaded_at is not None and now - loaded_at >= CAD_BUTTON_GRACE_S)
            ):
                return False, html
            time.sleep(PAGE_POLL_S)

    def get_product(self, part_number: str) -> ProductDetails:
        """Get full product details by part number.

        Raises ProductPageError when the part does not exist, the page does not load, or McMaster asks for a login.
        """
        url = self.get_product_url(part_number)

        if not self._sb:
            self.start()

        # Ensure we're logged in to see full product details
        self.ensure_logged_in()

        self._sb.open(url)
        time.sleep(1)
        html, specs = self._wait_for_specs()

        # Handle additional login prompt if it appears
        if self._is_blocked(html):
            self._handle_login_prompt(html)
            html, specs = self._wait_for_specs()

        name = self._page_name(BeautifulSoup(html, 'html.parser'))
        if not specs and (not name or self._is_blocked(html)):
            raise self._not_a_product_error(part_number, html)

        return ProductDetails(
            part_number=part_number,
            name=name,
            url=url,
            specs=specs,
            warning=None if specs else (
                f"The page showed no spec table within {PAGE_TIMEOUT_S:g} s; specs may exist on the page"
            ),
        )

    def download_cad(
        self,
        part_number: str,
        file_format: str = "3-D STEP",
        output_dir: Optional[str] = None,
        timeout: float = 30.0,
    ) -> dict:
        """Download authentic CAD model (STEP, SolidWorks, IGES, SAT, DWG, DXF, PDF) for a part.

        Args:
            part_number: McMaster-Carr part number (e.g., '91290A115', '9414T11', '1497K24')
            file_format: Desired CAD file format (e.g., '3-D STEP', '3-D SolidWorks', '3-D IGES', '2-D PDF')
            output_dir: Destination folder path (defaults to ./downloads)
            timeout: Maximum seconds to wait for the download to complete

        Returns:
            Dictionary with download details: success, part_number, format, file_name, file_path, size_bytes, sha256
        """
        part_num = part_number.strip().upper()
        if not part_num:
            return {"success": False, "error": "Part number is required", "part_number": part_number}

        format_target = cad_target(file_format)

        dest_dir = Path(output_dir).resolve() if output_dir else Path.cwd() / "downloads"
        dest_dir.mkdir(parents=True, exist_ok=True)

        if not self._sb:
            self.start()

        url = self.get_product_url(part_num)
        self._sb.activate_cdp_mode(url)
        time.sleep(1)

        # Check if CAD model is available for this part
        cad_available, html = self._wait_for_cad_button()
        if not cad_available:
            if self._is_blocked(html) or not self._has_spec_table(BeautifulSoup(html, 'html.parser')):
                return {
                    "success": False,
                    "error": str(self._not_a_product_error(part_num, html)),
                    "part_number": part_num,
                    "url": url,
                }
            return {
                "success": False,
                "error": f"No CAD model available for part {part_num} on McMaster-Carr",
                "part_number": part_num,
                "url": url,
            }

        # Open format dropdown
        try:
            self._sb.cdp.click('button[aria-label="Select CAD file type"]')
            time.sleep(1)
        except Exception as e:
            return {
                "success": False,
                "error": f"Failed to click CAD format dropdown: {e}",
                "part_number": part_num,
                "url": url,
            }

        # Select desired format
        options = self._cad_options()
        option = pick_cad_option(format_target, options)
        if options and option is None:
            return {
                "success": False,
                "error": f"Part {part_num} is not offered as '{format_target}'",
                "available_formats": options,
                "part_number": part_num,
                "url": url,
            }
        # Without a readable menu, look for the entry by name ('i': McMaster's capitals are not ours)
        option_selector = f'li[id="{option}"]' if option else f'li[id*="{format_target}" i]'
        try:
            self._sb.cdp.click(option_selector)
            time.sleep(1.5)
        except Exception as e:
            return {
                "success": False,
                "error": f"Requested format '{format_target}' not available for part {part_num}: {e}",
                "part_number": part_num,
                "url": url,
            }

        # Download into a private folder, then move the file into dest_dir: "the new file" in dest_dir is ambiguous
        # when parallel workers use it. The folder is not in dest_dir, since Chrome creates it again seconds after it
        # was deleted, to write a downloads.htm of its own.
        staging = Path(tempfile.mkdtemp(prefix="mcmaster-dl-"))
        try:
            self._sb.cdp.set_download_path(str(staging))
            try:
                self._sb.cdp.click('button[class*="downloadButton"]')
            except Exception as e:
                return {
                    "success": False,
                    "error": f"Failed to click download button: {e}",
                    "part_number": part_num,
                    "url": url,
                }
            staged = self._wait_for_download(staging, timeout)
            if staged is None:
                if self._is_blocked(self._sb.cdp.get_page_source()):
                    error = f"McMaster-Carr asks for a login to download part {part_num}; no file was saved"
                else:
                    error = f"Download timed out after {timeout} seconds"
                return {"success": False, "error": error, "part_number": part_num, "url": url}
            downloaded_file = self._move_into(staged, dest_dir)
        finally:
            self._remove_staging(staging)

        # Calculate SHA-256
        h = hashlib.sha256()
        with open(downloaded_file, "rb") as f:
            while chunk := f.read(65536):
                h.update(chunk)
        sha256_hash = h.hexdigest()

        result = {
            "success": True,
            "part_number": part_num,
            "format": format_target,
            "file_name": downloaded_file.name,
            "file_path": str(downloaded_file),
            "size_bytes": downloaded_file.stat().st_size,
            "sha256": sha256_hash,
            "url": url,
        }
        family = cad_family(format_target)
        extension = downloaded_file.suffix.lower()
        if family and extension != ".zip" and extension not in CAD_FORMATS[family][2]:
            result["warning"] = (f"Asked for {format_target}, but McMaster-Carr sent a "
                                 f"'{downloaded_file.suffix}' file. Check it before use.")
        return result

    def _cad_options(self) -> list[str]:
        """Ids of the entries in the open CAD format menu ('3-D STEP', ...); empty when the menu cannot be read."""
        raw = self._sb.cdp.evaluate(
            """JSON.stringify(Array.from(document.querySelectorAll('li[id]'), e => e.id))"""
        )
        try:
            ids = json.loads(raw)
        except (TypeError, ValueError):
            return []
        if not isinstance(ids, list):
            return []
        return [i for i in ids if cad_dimension(i) and '"' not in i and '\\' not in i]

    def _remove_staging(self, *folders: Path) -> None:
        """Delete these staging folders and, again, those of this browser's earlier downloads (see download_cad)."""
        self._staging_used = [*getattr(self, "_staging_used", []), *folders]
        for folder in self._staging_used:
            shutil.rmtree(folder, ignore_errors=True)

    @staticmethod
    def _wait_for_download(staging: Path, timeout: float) -> Optional[Path]:
        """The finished file in staging, or None after timeout seconds."""
        start_time = time.time()
        while time.time() - start_time < timeout:
            for name in os.listdir(staging):
                if name.endswith(('.crdownload', '.tmp', '.htm', '.html')):
                    continue
                candidate = staging / name
                try:
                    size = candidate.stat().st_size
                    time.sleep(0.5)
                    if size > 0 and candidate.stat().st_size == size:
                        return candidate
                except OSError:
                    pass
            time.sleep(0.5)
        return None

    @staticmethod
    def _move_into(source: Path, dest_dir: Path) -> Path:
        """Move a download into dest_dir, replacing an earlier copy. A copy that is open in a CAD program cannot be
        replaced on Windows: the new file then gets a number instead of being lost."""
        part = dest_dir / f".{uuid.uuid4().hex[:12]}.part"      # source may be on another drive: copy, then rename
        try:
            shutil.move(source, part)
            for n in range(1, 100):
                final = dest_dir / (source.name if n == 1 else f"{source.stem} ({n}){source.suffix}")
                if n > 1 and final.exists():
                    continue
                try:
                    os.replace(part, final)
                    return final
                except PermissionError:
                    if not final.exists():
                        raise
            raise PermissionError(f"Cannot write {source.name} into {dest_dir}")
        finally:
            part.unlink(missing_ok=True)

    def _analyze_page(self) -> PageState:
        """Analyze the current page and extract structured data."""
        if not self._sb:
            raise RuntimeError("Browser not initialized")

        html = self._sb.get_page_source()
        url = self._sb.get_current_url()
        soup = BeautifulSoup(html, 'html.parser')

        # Get title
        title_elem = soup.find('title')
        title = title_elem.get_text(strip=True) if title_elem else ""

        # Determine page type
        page_type = self._detect_page_type(url, title, soup)

        # Extract products if on a listing page
        products = []
        if page_type in ('search', 'category'):
            products = self._extract_product_list(soup)

        return PageState(
            url=url,
            title=title,
            page_type=page_type,
            products=products,
            raw_html=html
        )

    def _detect_page_type(self, url: str, title: str, soup: BeautifulSoup) -> str:
        """Detect what type of page we're on."""
        if url == "https://www.mcmaster.com/" or title == "McMaster-Carr":
            return 'home'

        # Check for product page (has spec table)
        if self._has_spec_table(soup):
            return 'product'

        # Check for search/category
        if ' | McMaster-Carr' in title:
            return 'search'

        return 'unknown'

    def _has_spec_table(self, soup: BeautifulSoup) -> bool:
        """Check if page has a product spec table."""
        for elem in soup.find_all(class_=True):
            classes = ' '.join(elem.get('class', []))
            if 'product-detail-spec-table' in classes:
                return True
        return False

    def _extract_specs(self, soup: BeautifulSoup) -> dict:
        """Extract product specs from the spec table."""
        specs = {}

        # Find spec table rows - they use CSS module classes with hash suffixes
        # Pattern: _product-detail-spec-table-row_XXXXX_N
        # Each row has two tableCell children: first is label, second is value
        for row in soup.find_all(class_=True):
            classes = ' '.join(row.get('class', []))
            if 'spec-table-row' in classes and 'indented' not in classes:
                # Get direct children with tableCell class
                cells = []
                for child in row.find_all(class_=True, recursive=False):
                    child_classes = ' '.join(child.get('class', []))
                    if 'tableCell' in child_classes:
                        # Preserve spaces around inline fractions and separate
                        # values rendered on individual lines.
                        cell = copy(child)
                        for br in cell.find_all('br'):
                            br.replace_with('\0')
                        parts = (' '.join(part.split()) for part in cell.get_text().split('\0'))
                        cells.append(', '.join(part for part in parts if part))

                if len(cells) >= 2:
                    label = cells[0]
                    value = cells[1]
                    if label and value:
                        specs[label] = value

        return specs

    def _extract_product_list(self, soup: BeautifulSoup) -> list[ProductSummary]:
        """Extract list of products from a search/category page.

        McMaster renders products in table cells. Part numbers appear in:
        1. Link hrefs (e.g., href="/47865K23")
        2. Image srcset URLs (e.g., 47865k23p3-c03a-digital.png)

        We collect from all sources and deduplicate. A part in a product table comes first, with its row's data.
        """
        products = self._extract_table_products(soup)
        # McMaster part numbers: 4-5 digits, 1-2 uppercase letters, 1-3 digits
        # Must start with non-zero digit and not be the first block of a GUID (41853bb0-1c2d-...)
        part_number_pattern = re.compile(r'\b([1-9]\d{3,4}[A-Z]{1,2}\d{1,3})\b(?!-[0-9A-F]{4}-)', re.IGNORECASE)

        # Look for product links with part number patterns in href
        for link in soup.find_all('a', href=True):
            href = link.get('href', '')
            match = re.search(r'[/=]([1-9]\d{3,4}[A-Z]{1,2}\d{1,3})(?:\?|$|/|&)', href, re.IGNORECASE)
            if match:
                part_num = match.group(1).upper()
                name = link.get_text(strip=True) or ""
                # Skip navigation/category links (they have "/" in the text or very short)
                if len(name) > 5 and len(name) < 200 and "/" not in name:
                    products.append(ProductSummary(
                        part_number=part_num,
                        name=name[:100],
                        url=f"https://www.mcmaster.com/{part_num}"
                    ))

        # Also look in image srcset URLs (McMaster embeds part numbers in filenames)
        for img in soup.find_all('img'):
            srcset = img.get('srcset', '') or img.get('src', '')
            matches = part_number_pattern.findall(srcset)
            for part_num_raw in matches:
                part_num = part_num_raw.upper()
                # Get name from alt attribute
                name = (img.get('alt', '') or img.get('title', '') or "").strip()
                if name and name.casefold() not in {'spec image', 'product image', 'image'} and len(name) < 200:
                    products.append(ProductSummary(
                        part_number=part_num,
                        name=name[:100],
                        url=f"https://www.mcmaster.com/{part_num}"
                    ))

        # Deduplicate by part number, preferring entries with names
        seen = {}
        for p in products:
            if p.part_number not in seen:
                seen[p.part_number] = p
            elif p.name and not seen[p.part_number].name:
                # Replace nameless entry with one that has a name
                seen[p.part_number] = p

        return list(seen.values())

    @staticmethod
    def _cell_text(cell) -> str:
        """A table cell's text on one line; '' for an empty cell (McMaster prints dashes there)."""
        cell = copy(cell)
        for br in cell.find_all('br'):
            br.replace_with(' ')
        text = re.sub(r'(\d)\x1f(?=\d+/\d)', r'\1 ', cell.get_text('\x1f'))      # 1 1/4 in two spans is not 11/4
        text = ' '.join(text.replace('\x1f', '').split()).rstrip(' ,')
        return '' if not text.strip('\u2014\u2013- ') else text

    def _extract_table_products(self, soup: BeautifulSoup) -> list[ProductSummary]:
        """The parts in McMaster's product tables, each named by its heading and group rows (material, thread size)
        and carrying the cells of its row under their column headers.

        One row can hold several parts (small pack, large pack), each in its own group of columns. A row that does
        not line up with the header gives its parts a name but no specs: a missing size is better than a wrong one.
        """
        products = []
        for table in soup.find_all('table'):
            header_rows = [r for r in table.find_all('tr') if 'headerRow' in ' '.join(r.get('class', []))]
            groups, labels = self._table_columns(header_rows)
            heading = table.find_previous('h2')
            title = self._cell_text(heading) if heading else ''
            currency = next((m.group() for c in table.select('td[class*="priceCell"]')
                             if (m := re.match(r'[^\d\s\u2014-]+', self._cell_text(c)))), '')
            pivots = []     # (colspan, text) of the open group rows; an inner group spans fewer columns
            for row in table.find_all('tr'):
                cells = row.find_all('td', recursive=False)
                if 'stackPivotRow' in ' '.join(row.get('class', [])) and cells:
                    span = int(cells[0].get('colspan') or 1)
                    pivots = [p for p in pivots if p[0] > span] + [(span, self._cell_text(cells[0]))]
                    continue
                parts = {}      # column -> part number
                for i, cell in enumerate(cells):
                    link = cell.find('a', href=re.compile(r'/[1-9]\d{3,4}[A-Z]{1,2}\d{1,3}(?:[/?#]|$)', re.IGNORECASE))
                    if link and 'partNumber' in ' '.join(cell.get('class', [])):
                        parts[i] = re.search(r'/([1-9]\d{3,4}[A-Z]{1,2}\d{1,3})(?:[/?#]|$)', link['href'],
                                             re.IGNORECASE).group(1).upper()
                if not parts:
                    continue
                aligned = len(cells) == len(labels) and all(
                    (c.get('colspan') or '1') == '1' and (c.get('rowspan') or '1') == '1' for c in cells)
                name = ', '.join(t for t in [title, *(text for _, text in pivots)] if t)
                part_groups = [groups[i][0] for i in parts] if aligned else []
                for column, part_num in parts.items():
                    specs = {}
                    # Two parts in one group of columns: which pack or price is whose cannot be told
                    own = groups[column][0] if aligned and part_groups.count(groups[column][0]) == 1 else None
                    if own is not None and groups[column][1]:
                        specs['Pack'] = groups[column][1]
                    for i, cell in enumerate(cells if aligned else []):
                        group, group_label = groups[i]
                        text = self._cell_text(cell)
                        if i in parts or not text or (group in part_groups and group != own):
                            continue
                        if 'priceCell' in ' '.join(cell.get('class', [])):
                            if own is None:
                                continue
                            label = ', '.join(t for t in ('Price', labels[i]) if t)
                            text = currency + text if text[0].isdigit() else text
                        elif group == own:
                            label = labels[i]
                        else:
                            label = ' '.join(t for t in (group_label, labels[i]) if t)
                        if label:
                            specs[label] = text
                    products.append(ProductSummary(
                        part_number=part_num, name=name or part_num, url=self.get_product_url(part_num), specs=specs))
        return products

    def _table_columns(self, header_rows: list) -> tuple[list, list]:
        """(groups, labels) of a product table's columns, without the leading picture column, which data rows do not
        have: groups[i] = (index, text) of the top header cell over column i, labels[i] = its bottom header."""
        if not header_rows:
            return [], []
        rows = []
        for row in (header_rows[0], header_rows[-1]):
            rows.append([(n, self._cell_text(th)) for n, th in enumerate(row.find_all('th', recursive=False))
                         for _ in range(int(th.get('colspan') or 1))])
        lead = sum('AboveStackPivot' in ' '.join(th.get('class', [])) for th in header_rows[-1].find_all('th'))
        groups, labels = rows[0][lead:], [text for _, text in rows[1][lead:]]
        if len(groups) != len(labels):
            return [], []
        if len(header_rows) == 1:
            groups = [(n, '') for n, _ in groups]
        return groups, labels

    @staticmethod
    def get_product_url(part_number: str) -> str:
        """Generate product URL."""
        return f"https://www.mcmaster.com/{urllib.parse.quote(part_number, safe='')}"

    @staticmethod
    def get_search_url(query: str) -> str:
        """Generate search URL. '#', '?', '%' and '+' are escaped: raw, they would cut off or change the query."""
        return f"https://www.mcmaster.com/{urllib.parse.quote(query, safe='/ ').replace(' ', '+')}"
