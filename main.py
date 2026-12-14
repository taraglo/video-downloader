from __future__ import annotations

import asyncio
import importlib
import json
import os
import re
import signal
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from types import ModuleType
from typing import Any, Final, Sequence, TypeVar
from urllib.parse import urljoin, urlparse

import aiohttp
import requests
from bs4 import BeautifulSoup, Tag
from requests.adapters import HTTPAdapter
from selenium import webdriver
from selenium.common.exceptions import (
    NoSuchFrameException,
    StaleElementReferenceException,
    WebDriverException,
)
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webelement import WebElement
from tqdm import tqdm
from urllib3.util.retry import Retry


# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #

def _load_settings() -> ModuleType | None:
    try:
        return importlib.import_module("settings")
    except ImportError:
        return None


_settings = _load_settings()

SAVE_DIR: Final[str] = str(getattr(_settings, "save_directory", "downloads"))
MAX_CONCURRENT: Final[int] = int(getattr(_settings, "max_concurrent_downloads", 4))

URL_FILE: Final[str] = "urls.txt"
STATE_FILE: Final[str] = ".download-state.json"
PROFILE_DIR: Final[str] = ".chrome-profile"

PAGE_TIMEOUT: Final[float] = 30.0
BROWSER_PAGE_TIMEOUT: Final[float] = 60.0
CHALLENGE_TIMEOUT: Final[float] = 300.0
POLL_INTERVAL: Final[float] = 1.0
SETTLE_DELAY: Final[float] = 0.75

PLAYER_POLL_TIMEOUT: Final[float] = 12.0
PLAYER_NUDGE_AFTER: Final[float] = 5.0
PLAYER_MAX_DEPTH: Final[int] = 3
TOP_FRAME_PROBE: Final[float] = 2.5
FRAME_PROBE: Final[float] = 4.0
PLAYER_PROBE: Final[float] = PLAYER_POLL_TIMEOUT
AD_PRIORITY_FLOOR: Final[int] = 50

PROGRESS_FLUSH_INTERVAL: Final[float] = 5.0

DOWNLOAD_TIMEOUT: Final[aiohttp.ClientTimeout] = aiohttp.ClientTimeout(
    total=None, sock_connect=30.0, sock_read=120.0
)
MAX_RETRIES: Final[int] = 3
MIN_QUALITY: Final[int] = 720

FALLBACK_UA: Final[str] = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

BASE_HEADERS: Final[dict[str, str]] = {
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}

BLOCK_MARKERS: Final[tuple[str, ...]] = (
    "just a moment",
    "checking your browser",
    "cf-browser-verification",
    "cf_chl_opt",
    "cf-challenge",
    "enable javascript and cookies to continue",
    "verifying you are human",
    "attention required!",
)

PLAYER_HOST_HINTS: Final[tuple[str, ...]] = (
    "bigcdn.cc",
    "mydaddy.cc",
    "bigcdn",
    "mydaddy",
    "daddy",
)

AD_HOST_MARKERS: Final[tuple[str, ...]] = (
    "doubleclick",
    "googlesyndication",
    "googletagmanager",
    "google-analytics",
    "google.com",
    "gstatic",
    "recaptcha",
    "cloudflare",
    "facebook",
    "twitter",
    "youtube",
    "disqus",
    "exoclick",
    "juicyads",
    "trafficjunky",
    "tsyndicate",
    "popads",
    "adsco",
    "stripchat",
    "chaturbate",
    "histats",
    "onclickads",
)

STEALTH_JS: Final[str] = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
"""

MEDIA_PROBE_JS: Final[str] = """
const out = [];
const push = (u) => { if (u) out.push(String(u)); };

document.querySelectorAll('video').forEach(v => {
  push(v.currentSrc);
  push(v.src);
  if (v.querySelectorAll) {
    v.querySelectorAll('source[src]').forEach(s => {
      push(s.src);
      push(s.getAttribute('src'));
    });
  }
});
document.querySelectorAll('source[src]').forEach(s => {
  push(s.src);
  push(s.getAttribute('src'));
});
document.querySelectorAll('a[href*=".mp4"]').forEach(a => push(a.href));
document.querySelectorAll('[data-src*=".mp4"], [data-url*=".mp4"]').forEach(el => {
  push(el.getAttribute('data-src'));
  push(el.getAttribute('data-url'));
});

try {
  performance.getEntriesByType('resource').forEach(e => {
    if (e && typeof e.name === 'string' && e.name.includes('.mp4')) push(e.name);
  });
} catch (err) { /* ignore */ }

return out;
"""

NUDGE_JS: Final[str] = """
try {
  document.querySelectorAll('video').forEach(v => {
    v.muted = true;
    const p = v.play && v.play();
    if (p && p.catch) p.catch(() => {});
  });
  document.querySelectorAll(
    '.play, .vjs-big-play-button, .plyr__control, [class*="play"]'
  ).forEach(el => { try { el.click(); } catch (e) {} });
} catch (err) { /* ignore */ }
return true;
"""

EPORNER: Final[str] = "https://www.eporner.com"
HQPORNER: Final[str] = "https://hqporner.com"

QUALITY_RE: Final[re.Pattern[str]] = re.compile(r"-(\d+)p(-av1)?\.mp4$", re.IGNORECASE)
HDPORN_RE: Final[re.Pattern[str]] = re.compile(r"/hdporn/(\d+)-(.+?)\.html")
PLAYER_QUALITY_RES: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"/(\d{3,4})\.mp4"),
    re.compile(r"[-_](\d{3,4})p\.mp4", re.IGNORECASE),
    re.compile(r"/(\d{3,4})p\.mp4", re.IGNORECASE),
    re.compile(r"(\d{3,4})x(\d{3,4})\.mp4", re.IGNORECASE),
)
PREVIEW_MARKERS: Final[tuple[str, ...]] = ("preview", "trailer", "/thumbs/", "poster")

PLAYER_SKIP_PRIORITY: Final[int] = 99


# --------------------------------------------------------------------------- #
# errors
# --------------------------------------------------------------------------- #

class ExtractionError(LookupError):
    """A page loaded but did not contain what we need."""


class SkippedByUser(ExtractionError):
    """The user declined an ambiguous match."""


class ChallengeTimeout(RuntimeError):
    """The human did not clear the interstitial in time."""


class BrowserClosed(RuntimeError):
    """The Chrome window disappeared mid-run."""


# --------------------------------------------------------------------------- #
# interrupt flag
# --------------------------------------------------------------------------- #

_stop = threading.Event()


def _install_interrupt_handler() -> None:
    def handler(signum: int, frame: Any) -> None:
        if _stop.is_set():
            raise KeyboardInterrupt
        _stop.set()
        print(
            "\n   Ctrl+C — finishing in-flight downloads. "
            "Press again to abort immediately.",
            flush=True,
        )

    signal.signal(signal.SIGINT, handler)
    with suppress(AttributeError, ValueError):
        signal.signal(signal.SIGTERM, handler)


# --------------------------------------------------------------------------- #
# state
# --------------------------------------------------------------------------- #

T = TypeVar("T")


@dataclass
class DownloadParams:
    url: str
    model: str
    title: str
    referer: str = ""


@dataclass
class MediaHit:
    url: str
    referer: str


failed_downloads: list[str] = []


class DownloadState:
    """Persistent per-URL record so runs resume instead of restarting."""

    def __init__(self, path: str) -> None:
        self._path = path
        self._entries: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        try:
            with open(self._path, encoding="utf-8") as handle:
                raw: Any = json.load(handle)
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for url, entry in raw.items():
            if isinstance(url, str) and isinstance(entry, dict):
                self._entries[url] = entry

    def save(self) -> None:
        tmp = self._path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(self._entries, handle, indent=2, sort_keys=True)
            os.replace(tmp, self._path)
        except OSError:
            pass

    def entry(self, url: str) -> dict[str, Any]:
        return self._entries.setdefault(
            url, {"status": "pending", "filename": "", "bytes": 0, "total": 0}
        )

    def filename_for(self, url: str) -> str:
        return str(self.entry(url).get("filename") or "")

    def filenames(self) -> set[str]:
        return {
            str(entry.get("filename"))
            for entry in self._entries.values()
            if entry.get("filename")
        }

    def is_done(self, url: str) -> bool:
        entry = self._entries.get(url)
        if entry is None or entry.get("status") != "done":
            return False
        name = str(entry.get("filename") or "")
        return bool(name) and os.path.exists(os.path.join(SAVE_DIR, name))

    def mark_partial(
        self, url: str, filename: str, written: int, total: int
    ) -> None:
        entry = self.entry(url)
        entry["status"] = "partial"
        entry["filename"] = filename
        entry["bytes"] = written
        entry["total"] = total

    def mark_done(self, url: str, filename: str, total: int) -> None:
        entry = self.entry(url)
        entry["status"] = "done"
        entry["filename"] = filename
        entry["bytes"] = total
        entry["total"] = total

    def mark_failed(self, url: str, filename: str, written: int) -> None:
        entry = self.entry(url)
        entry["status"] = "failed"
        entry["filename"] = filename
        entry["bytes"] = written


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #

def format_name(file_name: str) -> str:
    file_name = file_name.lower().strip()
    stem, ext = os.path.splitext(file_name)
    if ext not in {".mp4", ".jpg", ".png"}:
        stem, ext = file_name, ""

    stem = stem.translate(str.maketrans({c: " " for c in ",/;-"}))
    stem = stem.translate(str.maketrans({c: "" for c in "\\?!:'\"`"}))

    words = stem.split()
    if not words:
        return "untitled" + ext
    return "-".join(words) + ext


def sanitize_stem(text: str) -> str:
    """Lowercase, drop junk punctuation, collapse runs to single dashes.

    Underscores are preserved so they can act as the model/title separator.
    """
    text = text.lower().strip()
    text = text.translate(str.maketrans({c: " " for c in ",/;-"}))
    text = text.translate(str.maketrans({c: "" for c in "\\?!:'\"`"}))
    return "-".join(text.split())


def normalize_names(raw: str) -> str:
    """'a, b & c' -> 'a and b and c'."""
    parts = [
        part.strip()
        for part in re.split(r"\s*(?:,|&|\band\b)\s*", raw)
        if part.strip()
    ]
    return " and ".join(parts)


def format_time_descriptive(seconds_total: float) -> str:
    hours, remainder = divmod(seconds_total, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours >= 1:
        return f"{int(hours):02} hrs {int(minutes):02} min {int(seconds):02} sec"
    if minutes >= 1:
        return f"{int(minutes)} min {int(seconds)} sec"
    return f"{seconds:.2f} seconds"


def first(nodes: Sequence[T], default: T | None = None) -> T | None:
    """Safe ``[0]`` — returns ``default`` instead of raising ``IndexError``."""
    return nodes[0] if nodes else default


def text_of(node: Tag | None, default: str = "") -> str:
    return node.get_text(" ", strip=True) if node is not None else default


def attr(node: Tag, name: str) -> str:
    value: Any = node.get(name)
    if isinstance(value, list):
        return " ".join(str(item) for item in value)
    return "" if value is None else str(value)


def absolutize(url: str, base: str) -> str:
    url = url.strip()
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("http"):
        return url
    return urljoin(base, url)


def looks_blocked(html: str) -> bool:
    """Heuristic: does this markup look like a Cloudflare interstitial?"""
    lowered = html[:40000].lower()
    if any(marker in lowered for marker in BLOCK_MARKERS):
        return True
    return len(html) < 3000 and "<title>" in lowered


def base_headers(user_agent: str) -> dict[str, str]:
    return {**BASE_HEADERS, "User-Agent": user_agent}


def quality_of(url: str) -> int:
    """Best-effort resolution extraction from a media URL, 0 when unknown."""
    path = url.split("?")[0].split("#")[0]
    for pattern in PLAYER_QUALITY_RES:
        match = pattern.search(path)
        if match is not None:
            if match.lastindex and match.lastindex >= 2:
                return min(int(match.group(1)), int(match.group(2)))
            return int(match.group(1))
    return 0


def is_usable_media(url: str) -> bool:
    lowered = url.lower()
    if not lowered.startswith(("http://", "https://")):
        return False
    if ".mp4" not in lowered:
        return False
    return not any(marker in lowered for marker in PREVIEW_MARKERS)


def host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def player_priority(url: str) -> int:
    """Lower is better. ``PLAYER_SKIP_PRIORITY`` means 'not a player frame'."""
    host = host_of(url)
    if not host:
        return PLAYER_SKIP_PRIORITY
    if any(hint in host for hint in PLAYER_HOST_HINTS):
        return 0
    if host.endswith("hqporner.com") or host.endswith("eporner.com"):
        return PLAYER_SKIP_PRIORITY
    if any(marker in host for marker in AD_HOST_MARKERS):
        return 50
    return 10


def player_candidates_from_soup(soup: BeautifulSoup, page_url: str) -> list[str]:
    """Cross-origin frames on a page, best guess first."""
    found: list[str] = []
    for node in soup.select("iframe[src], iframe[data-src], div[src], div[data-src]"):
        src = attr(node, "src") or attr(node, "data-src")
        if not src:
            continue
        resolved = absolutize(src, page_url)
        if player_priority(resolved) >= PLAYER_SKIP_PRIORITY:
            continue
        if resolved not in found:
            found.append(resolved)

    found.sort(key=player_priority)
    return found


# --------------------------------------------------------------------------- #
# browser gate
# --------------------------------------------------------------------------- #

class BrowserGate:
    """Owns the visible Chrome window, the handshake and the player probing."""

    def __init__(self, profile_dir: str) -> None:
        self._driver: webdriver.Chrome | None = None
        self._user_agent: str = FALLBACK_UA
        self._profile_dir = profile_dir

    @property
    def driver(self) -> webdriver.Chrome:
        if self._driver is None:
            raise BrowserClosed("browser is not running")
        return self._driver

    @property
    def user_agent(self) -> str:
        return self._user_agent

    def start(self, url: str) -> None:
        options = ChromeOptions()
        # deliberately NOT headless — the human has to see the challenge
        options.add_argument("--start-maximized")
        options.add_argument("--disable-blink-features=AutomationControlled")
        options.add_argument("--disable-infobars")
        options.add_argument("--autoplay-policy=no-user-gesture-required")
        options.add_argument(f"--user-data-dir={os.path.abspath(self._profile_dir)}")
        options.add_argument("--profile-directory=Default")
        options.add_experimental_option("excludeSwitches", ["enable-automation"])
        options.add_experimental_option("useAutomationExtension", False)

        self._driver = webdriver.Chrome(options=options)
        self._driver.set_page_load_timeout(BROWSER_PAGE_TIMEOUT)
        self._driver.execute_cdp_cmd(
            "Page.addScriptToEvaluateOnNewDocument", {"source": STEALTH_JS}
        )
        self._navigate(url)

        agent = self._driver.execute_script("return navigator.userAgent;")
        if isinstance(agent, str) and agent:
            self._user_agent = agent

    def close(self) -> None:
        if self._driver is None:
            return
        try:
            self._driver.quit()
        except WebDriverException:
            pass
        finally:
            self._driver = None

    # -- navigation ---------------------------------------------------------

    def _navigate(self, url: str) -> None:
        try:
            self.driver.get(url)
        except WebDriverException:
            # a slow/challenged page often times out the load event; the
            # document is usually still usable, so keep going.
            pass

    def _wait_ready(self, timeout: float = 20.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if (
                    str(self.driver.execute_script("return document.readyState;"))
                    == "complete"
                ):
                    return
            except WebDriverException as exc:
                raise BrowserClosed("the Chrome window was closed") from exc
            time.sleep(0.25)

    def _is_clear(self, target: str) -> bool:
        try:
            state = str(self.driver.execute_script("return document.readyState;"))
            current = self.driver.current_url
            source = self.driver.page_source
        except WebDriverException as exc:
            raise BrowserClosed("the Chrome window was closed") from exc

        if state != "complete":
            return False
        if current.startswith(("about:", "chrome-error://", "data:")):
            return False
        if current.split("#")[0] != target.split("#")[0] and looks_blocked(source):
            return False
        return not looks_blocked(source)

    def wait_for_clearance(self, url: str) -> None:
        print(
            "\n"
            "   ----------------------------------------------------------------\n"
            "   Cloudflare is showing a challenge.\n"
            "   -> Switch to the Chrome window and clear it (checkbox / puzzle).\n"
            "   -> The script resumes by itself as soon as the page is real.\n"
            "   -> Give it up to 5 minutes. Leave the window open.\n"
            "   ----------------------------------------------------------------\n",
            flush=True,
        )

        deadline = time.monotonic() + CHALLENGE_TIMEOUT
        last_note = time.monotonic()

        while True:
            if self._is_clear(url):
                time.sleep(SETTLE_DELAY)  # let the clearance cookie land
                print("   clearance detected — continuing\n", flush=True)
                return
            if _stop.is_set():
                print("   interrupted while waiting for clearance\n", flush=True)
                return
            if time.monotonic() >= deadline:
                raise ChallengeTimeout(
                    f"still challenged after {CHALLENGE_TIMEOUT:.0f}s: {url}"
                )
            if time.monotonic() - last_note >= 15.0:
                remaining = max(0.0, deadline - time.monotonic())
                print(f"   ... still waiting ({remaining:.0f}s left)", flush=True)
                last_note = time.monotonic()
            time.sleep(POLL_INTERVAL)

    def open_gate(self, url: str) -> None:
        """Land on the first URL and block until the human has cleared it."""
        self.start(url)
        if looks_blocked(self.driver.page_source):
            self.wait_for_clearance(url)
        else:
            print("   landing page loaded without a challenge")

    def cookies(self) -> dict[str, str]:
        jar: dict[str, str] = {}
        try:
            raw = self.driver.get_cookies()
        except WebDriverException as exc:
            raise BrowserClosed("the Chrome window was closed") from exc
        for cookie in raw:
            name = str(cookie.get("name", ""))
            value = str(cookie.get("value", ""))
            if name:
                jar[name] = value
        return jar

    def browser_html(self, url: str) -> str:
        """Load through the browser, waiting for a human if challenged."""
        self._navigate(url)
        if looks_blocked(self.driver.page_source):
            self.wait_for_clearance(url)
        return self.driver.page_source

    # -- player probing -----------------------------------------------------

    def _probe_current_frame(self) -> list[str]:
        try:
            raw: Any = self.driver.execute_script(MEDIA_PROBE_JS)
        except WebDriverException:
            return []
        if not isinstance(raw, list):
            return []
        return [str(item) for item in raw if isinstance(item, str)]

    def _nudge_player(self) -> None:
        try:
            self.driver.execute_script(NUDGE_JS)
        except WebDriverException:
            pass

    def _collect_media(
        self, base: str, hits: list[MediaHit], timeout: float
    ) -> bool:
        """Poll the current frame for media URLs; True if anything was found."""
        started = time.monotonic()
        nudge_after = min(PLAYER_NUDGE_AFTER, timeout * 0.5)
        nudged = False
        known = {hit.url for hit in hits}

        while True:
            found = False
            for candidate in self._probe_current_frame():
                url = absolutize(candidate, base)
                if not is_usable_media(url) or url in known:
                    continue
                known.add(url)
                hits.append(MediaHit(url=url, referer=base))
                found = True

            if found:
                return True

            elapsed = time.monotonic() - started
            if not nudged and elapsed >= nudge_after:
                self._nudge_player()
                nudged = True
            if elapsed >= timeout:
                return False
            time.sleep(0.5)

    def _ranked_frames(
        self, base: str, seen: set[str]
    ) -> list[tuple[int, WebElement, str]]:
        try:
            frames: list[WebElement] = self.driver.find_elements(
                By.CSS_SELECTOR, "iframe"
            )
        except WebDriverException:
            return []

        ranked: list[tuple[int, WebElement, str]] = []
        for frame in frames:
            try:
                src = frame.get_attribute("src") or frame.get_attribute("data-src") or ""
            except (StaleElementReferenceException, WebDriverException):
                continue
            if not src:
                continue

            resolved = absolutize(src, base)
            priority = player_priority(resolved)
            if priority >= PLAYER_SKIP_PRIORITY or resolved in seen:
                continue

            seen.add(resolved)
            ranked.append((priority, frame, resolved))

        ranked.sort(key=lambda item: item[0])
        return ranked

    def _dig_for_media(
        self,
        base: str,
        hits: list[MediaHit],
        seen: set[str],
        depth: int,
        timeout: float,
    ) -> None:
        if depth > PLAYER_MAX_DEPTH:
            return

        before = len(hits)
        self._collect_media(base, hits, timeout)

        # a frame that yielded media is the player itself — wrappers are empty
        if len(hits) > before:
            return

        for priority, frame, resolved in self._ranked_frames(base, seen):
            # player already found; don't burn 4 s on each ad frame
            if hits and priority >= AD_PRIORITY_FLOOR:
                break
            try:
                self.driver.switch_to.frame(frame)
            except (
                NoSuchFrameException,
                StaleElementReferenceException,
                WebDriverException,
            ):
                continue
            try:
                self._wait_ready(10.0)
                child_timeout = PLAYER_PROBE if priority == 0 else FRAME_PROBE
                self._dig_for_media(resolved, hits, seen, depth + 1, child_timeout)
            finally:
                try:
                    self.driver.switch_to.parent_frame()
                except WebDriverException:
                    pass

    def player_media(self, page_url: str) -> list[MediaHit]:
        """Load a video page and harvest every playable mp4 URL from it."""
        self._navigate(page_url)
        self._wait_ready()

        if looks_blocked(self.driver.page_source):
            self.wait_for_clearance(page_url)

        hits: list[MediaHit] = []
        seen: set[str] = set()
        self._dig_for_media(page_url, hits, seen, 0, TOP_FRAME_PROBE)

        # some layouts park the player in a lazy div[src] that never becomes
        # a real iframe — navigate to it directly
        if not hits:
            try:
                lazy: list[WebElement] = self.driver.find_elements(
                    By.CSS_SELECTOR, "div[src], div[data-src]"
                )
            except WebDriverException:
                lazy = []

            pending: list[tuple[int, str]] = []
            for node in lazy:
                try:
                    src = (
                        node.get_attribute("src")
                        or node.get_attribute("data-src")
                        or ""
                    )
                except (StaleElementReferenceException, WebDriverException):
                    continue
                resolved = absolutize(src, page_url)
                priority = player_priority(resolved)
                if not resolved or priority >= PLAYER_SKIP_PRIORITY:
                    continue
                if resolved in seen:
                    continue
                seen.add(resolved)
                pending.append((priority, resolved))

            pending.sort(key=lambda item: item[0])
            for _, resolved in pending:
                self._navigate(resolved)
                self._wait_ready()
                self._collect_media(resolved, hits, FRAME_PROBE)
                if hits:
                    break

        try:
            self.driver.switch_to.default_content()
        except WebDriverException:
            pass

        return hits


# --------------------------------------------------------------------------- #
# fetcher
# --------------------------------------------------------------------------- #

def make_session(user_agent: str, cookies: dict[str, str]) -> requests.Session:
    session = requests.Session()
    session.headers.update(base_headers(user_agent))
    session.cookies.update(cookies)

    retry = Retry(
        total=MAX_RETRIES,
        backoff_factor=1.0,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


@dataclass
class Fetcher:
    """Requests first with the harvested clearance; browser as the fallback."""

    gate: BrowserGate
    session: requests.Session

    def __call__(self, url: str) -> str:
        try:
            response = self.session.get(url, timeout=PAGE_TIMEOUT)
            if response.ok and not looks_blocked(response.text):
                return response.text
            print(f"   requests got {response.status_code}, using browser")
        except requests.RequestException as exc:
            print(f"   requests failed ({type(exc).__name__}), using browser")
        return self.gate.browser_html(url)

    def soup(self, url: str) -> BeautifulSoup:
        return BeautifulSoup(self(url), "html.parser")


# --------------------------------------------------------------------------- #
# eporner
# --------------------------------------------------------------------------- #

def pick_best_download(anchors: Sequence[Tag]) -> str | None:
    """Highest quality wins; h264 preferred over AV1 at equal quality."""
    candidates: list[tuple[int, int, str]] = []
    for anchor in anchors:
        href = attr(anchor, "href")
        match = QUALITY_RE.search(href)
        if match is None:
            continue
        quality = int(match.group(1))
        is_av1 = 1 if match.group(2) else 0
        candidates.append((quality, 1 - is_av1, href))

    if not candidates:
        return None

    candidates.sort(key=lambda item: (item[0], item[1]))
    quality, _, href = candidates[-1]
    if quality < MIN_QUALITY:
        return None
    return href


def handle_eporner(url: str, soup: BeautifulSoup) -> DownloadParams:
    download_box = soup.select_one("#hd-porn-dload") or soup.select_one("#downloaddiv")
    if download_box is None:
        raise ExtractionError("no download section (blocked or layout changed)")

    download_url = pick_best_download(download_box.select("a[href*='/dload/']"))
    if download_url is None:
        raise ExtractionError(f"no download link at {MIN_QUALITY}p or better")

    heading = soup.select_one("#video-info h1") or soup.select_one("h1")
    if heading is None:
        raise ExtractionError("no title element")

    for span in heading.select("span.vid-length, span.vid-quality"):
        span.decompose()

    video_title = heading.get_text(" ", strip=True)
    if not video_title:
        raise ExtractionError("empty title")

    model = "_"
    performers = soup.select("li[class*='vit-pornstar']")
    if performers:
        names = normalize_names(text_of(performers[0]))
        if names:
            model = names

    return DownloadParams(
        url=absolutize(download_url, EPORNER),
        model=model,
        title=video_title,
        referer=url,
    )


# --------------------------------------------------------------------------- #
# hqporner
# --------------------------------------------------------------------------- #

def search_query_from_url(url: str) -> tuple[str | None, list[str]]:
    """(id, words) from /hdporn/128960-some_title.html — no blind slicing."""
    match = HDPORN_RE.search(url)
    if match is None:
        return None, []
    words = [word for word in re.split(r"[_\-+]", match.group(2)) if word]
    return match.group(1), words


def resolve_hqporner_url(url: str, fetcher: Fetcher) -> str:
    """If the hdporn link is dead, search and let the human choose."""
    _, words = search_query_from_url(url)
    if not words:
        raise ExtractionError("cannot derive a search query from the URL")

    search_soup = fetcher.soup(f"{HQPORNER}/?q={'+'.join(words)}")
    results = list(
        dict.fromkeys(
            href
            for anchor in search_soup.select(
                "a.image.featured.non-overlay, a.non-overlay"
            )
            if (href := attr(anchor, "href")) and "/hdporn/" in href
        )
    )

    if not results:
        raise ExtractionError("search returned no results")

    if len(results) == 1:
        print("   found exactly one match, using it")
        return absolutize(results[0], HQPORNER)

    print("   found multiple videos:")
    scored: list[tuple[int, int, str]] = []
    for index, href in enumerate(results):
        matched = sum(1 for word in words if word.lower() in href.lower())
        scored.append((matched, index, href))
        print(f"     {index}. {href}  (score {matched})")

    scored.sort(reverse=True)
    choice = input("   Select a video index, or 69 to skip: ").strip()

    if choice == "69" or not choice.isdigit():
        raise SkippedByUser("skipped by user")
    index = int(choice)
    if index >= len(results):
        raise ExtractionError("index out of range")

    return absolutize(results[index], HQPORNER)


def pick_best_media(hits: Sequence[MediaHit]) -> MediaHit:
    """Highest resolution hit; raises when everything is below the floor."""
    usable = [hit for hit in hits if quality_of(hit.url) > 0]
    if not usable:
        raise ExtractionError(f"no source at {MIN_QUALITY}p or better")

    usable.sort(key=lambda hit: quality_of(hit.url))
    best = usable[-1]
    if quality_of(best.url) < MIN_QUALITY:
        raise ExtractionError(f"only {quality_of(best.url)}p available")
    return best


def handle_hqporner(url: str, soup: BeautifulSoup, fetcher: Fetcher) -> DownloadParams:
    if soup.select_one("section.box.highlight"):
        print("   dead link, searching for a replacement")
        url = resolve_hqporner_url(url, fetcher)
        soup = fetcher.soup(url)

    if not player_candidates_from_soup(soup, url):
        raise ExtractionError(
            "no player frame found (expected a bigcdn.cc / mydaddy.cc iframe)"
        )

    heading = soup.select_one("h1.main-h1") or soup.select_one("h1")
    if heading is None:
        raise ExtractionError("no title element")

    video_title = text_of(heading)
    if not video_title:
        raise ExtractionError("empty title")

    model = "_"
    performers = soup.select("li.icon.fa-star-o")
    if performers:
        names = re.sub(
            r"^featuring\s+", "", text_of(performers[0]), flags=re.IGNORECASE
        )
        names = normalize_names(names)
        if names:
            model = names

    hits = fetcher.gate.player_media(url)
    if not hits:
        raise ExtractionError("player exposed no mp4 source (JS shell or ad gate)")

    best = pick_best_media(hits)

    return DownloadParams(
        url=best.url,
        model=model,
        title=video_title,
        referer=best.referer or url,
    )


# --------------------------------------------------------------------------- #
# collection
# --------------------------------------------------------------------------- #

def load_urls(path: str) -> list[str]:
    if not os.path.exists(path):
        raise SystemExit(f"{path} not found")

    urls: list[str] = []
    with open(path, encoding="utf-8") as handle:
        for raw in handle:
            line = raw.strip()
            if line and not line.startswith("#"):
                urls.append(line)
    return urls


def scrape_one(fetcher: Fetcher, url: str) -> DownloadParams | None:
    """Extract a single URL. Returns None on a recoverable failure."""
    try:
        soup = fetcher.soup(url)
        if "eporner.com" in url:
            return handle_eporner(url, soup)
        if "hqporner.com" in url:
            return handle_hqporner(url, soup, fetcher)
        raise ExtractionError("unsupported host")
    except SkippedByUser as exc:
        print(f"   skipped: {exc}")
        return None
    except (ExtractionError, requests.RequestException, WebDriverException) as exc:
        failed_downloads.append(url)
        print(f"   Error: {type(exc).__name__}: {exc}")
        return None


# --------------------------------------------------------------------------- #
# downloading
# --------------------------------------------------------------------------- #

def build_filename(params: DownloadParams) -> str:
    title = params.title
    model = params.model.strip()

    if model and model != "_" and model.lower() in title.lower():
        title = re.sub(re.escape(model), "", title, count=1, flags=re.IGNORECASE)

    title_part = sanitize_stem(title) or "untitled"
    if not model or model == "_":
        return title_part + ".mp4"

    model_part = sanitize_stem(model)
    if not model_part:
        return title_part + ".mp4"

    return f"{model_part}_{title_part}.mp4"


def unique_filename(base: str, state: DownloadState) -> str:
    stem, ext = os.path.splitext(base)
    candidate = base
    counter = 2
    taken = state.filenames()
    while candidate in taken or os.path.exists(os.path.join(SAVE_DIR, candidate)):
        candidate = f"{stem}-{counter}{ext}"
        counter += 1
    return candidate


async def download(
    client: aiohttp.ClientSession,
    params: DownloadParams,
    index: int,
    user_agent: str,
    cookies: dict[str, str],
    state: DownloadState,
) -> None:
    filename = state.filename_for(params.url) or unique_filename(
        build_filename(params), state
    )
    target = os.path.join(SAVE_DIR, filename)
    part = target + ".part"

    if state.is_done(params.url) and os.path.exists(target):
        print(f"{index:02d}. {filename} — already complete")
        return

    display = f"{index:02d}. {filename[:37].ljust(37)} "

    headers = {
        **base_headers(user_agent),
        "Referer": params.referer or params.url,
        "Accept": "*/*",
        "Sec-Fetch-Dest": "video",
        "Sec-Fetch-Mode": "no-cors",
        "Sec-Fetch-Site": "cross-site",
    }

    resume_from = os.path.getsize(part) if os.path.exists(part) else 0
    if resume_from:
        print(f"{display} resuming at {resume_from / 1048576:.1f} MiB")
    if resume_from:
        headers["Range"] = f"bytes={resume_from}-"

    written = resume_from
    total = resume_from
    last_flush = time.monotonic()
    state.mark_partial(params.url, filename, written, total)
    state.save()

    try:
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                async with client.get(
                    params.url,
                    headers=headers,
                    cookies=cookies,
                    timeout=DOWNLOAD_TIMEOUT,
                ) as response:
                    if response.status == 416:
                        os.replace(part, target)
                        state.mark_done(params.url, filename, written)
                        print(f"{display} already complete")
                        return
                    if response.status not in (200, 206):
                        raise aiohttp.ClientResponseError(
                            response.request_info,
                            response.history,
                            status=response.status,
                            message=str(response.reason),
                        )

                    if response.status == 200:
                        resume_from = 0
                        written = 0

                    total = int(response.headers.get("content-length", 0)) + resume_from
                    mode = "ab" if resume_from else "wb"

                    with open(part, mode) as handle, tqdm(
                        total=total,
                        initial=resume_from,
                        unit="B",
                        unit_scale=True,
                        desc=display,
                        leave=True,
                    ) as bar:
                        async for chunk in response.content.iter_chunked(1024 * 1024):
                            handle.write(chunk)
                            bar.update(len(chunk))
                            written += len(chunk)
                            if time.monotonic() - last_flush >= PROGRESS_FLUSH_INTERVAL:
                                state.mark_partial(params.url, filename, written, total)
                                state.save()
                                last_flush = time.monotonic()

                os.replace(part, target)
                state.mark_done(params.url, filename, written)
                return
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if attempt == MAX_RETRIES:
                    raise
                print(f"\n   retry {attempt}/{MAX_RETRIES - 1} for {filename}: {exc}")
                await asyncio.sleep(2.0 * attempt)
    finally:
        # runs on success, failure and cancellation alike
        if not state.is_done(params.url):
            state.mark_partial(params.url, filename, written, total)
        state.save()


async def worker(
    queue: "asyncio.Queue[tuple[DownloadParams, int]]",
    client: aiohttp.ClientSession,
    user_agent: str,
    cookies: dict[str, str],
    state: DownloadState,
) -> None:
    while True:
        params, counter = await queue.get()
        try:
            await download(client, params, counter, user_agent, cookies, state)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - worker must never die
            failed_downloads.append(params.url)
            state.mark_failed(params.url, state.filename_for(params.url), 0)
            state.save()
            print(f"\n   Error downloading {params.title}: {exc}")
        finally:
            queue.task_done()


# --------------------------------------------------------------------------- #
# pipeline
# --------------------------------------------------------------------------- #

async def run_pipeline(
    urls: Sequence[str],
    fetcher: Fetcher,
    state: DownloadState,
    user_agent: str,
    cookies: dict[str, str],
) -> None:
    """Scrape one URL, hand it straight to a worker, repeat."""
    loop = asyncio.get_running_loop()
    os.makedirs(SAVE_DIR, exist_ok=True)

    concurrency = max(1, min(MAX_CONCURRENT, len(urls) or 1))
    connector = aiohttp.TCPConnector(ssl=False, limit=concurrency)

    async with aiohttp.ClientSession(connector=connector) as client:
        queue: asyncio.Queue[tuple[DownloadParams, int]] = asyncio.Queue()
        workers = [
            asyncio.create_task(
                worker(queue, client, user_agent, cookies, state)
            )
            for _ in range(concurrency)
        ]

        counter = 0
        try:
            for url in urls:
                if _stop.is_set():
                    print("   stopped — no further URLs will be scraped")
                    break
                if state.is_done(url):
                    print(f"   already downloaded, skipping: {url}")
                    continue

                print(f"{counter + 1}. {url}")
                try:
                    params = await loop.run_in_executor(
                        None, scrape_one, fetcher, url
                    )
                except BrowserClosed as exc:
                    print(f"\n   browser gone ({exc}) — draining queue")
                    _stop.set()
                    break

                if params is None:
                    counter += 1
                    continue

                queue.put_nowait((params, counter))
                counter += 1

            await queue.join()
        finally:
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            state.save()


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #

def main() -> int:
    started = time.perf_counter()
    _install_interrupt_handler()

    urls = load_urls(URL_FILE)
    if not urls:
        print(f"{URL_FILE} is empty")
        return 1

    state = DownloadState(STATE_FILE)
    pending = [url for url in urls if not state.is_done(url)]
    if not pending:
        print("Everything in the list is already downloaded.")
        return 0
    if len(pending) != len(urls):
        print(f"{len(urls) - len(pending)} URL(s) already done, {len(pending)} to go")

    gate = BrowserGate(PROFILE_DIR)
    cookies: dict[str, str] = {}
    user_agent = FALLBACK_UA

    try:
        print(f"Opening browser on the first pending URL...")
        gate.open_gate(pending[0])
        user_agent = gate.user_agent
        cookies = gate.cookies()
        print(f"   captured {len(cookies)} cookie(s), UA pinned to the browser")

        session = make_session(user_agent, cookies)
        asyncio.run(
            run_pipeline(pending, Fetcher(gate, session), state, user_agent, cookies)
        )
    except ChallengeTimeout as exc:
        print(f"\nchallenge not cleared: {exc}")
        return 1
    except BrowserClosed as exc:
        print(f"\n{exc}")
        return 1
    except KeyboardInterrupt:
        print("\n   aborted — progress saved, rerun to resume")
    finally:
        state.save()
        gate.close()

    if failed_downloads:
        print("\n\nFailed:")
        for item in dict.fromkeys(failed_downloads):
            print(item)

    done = sum(1 for url in urls if state.is_done(url))
    print(f"\n{done}/{len(urls)} complete")
    print(
        "Process finished in "
        + format_time_descriptive(time.perf_counter() - started)
        + "\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
