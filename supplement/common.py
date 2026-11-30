"""Shared plumbing for the Awwwards / Codrops harvesters.

PoliteClient         rate-limited, cached HTTP; obeys robots.txt; backs off on 429/503
RequestsTransport    default transport (plain HTTP)
PlaywrightTransport  optional real-browser transport (--browser) for JS-rendered pages
write_csv/write_json exporters
SeenStore            remembers what was already reported so each run surfaces only new items
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import os
import random
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import urlparse

import requests
from protego import Protego

log = logging.getLogger("harvest")

DEFAULT_UA = "Mozilla/5.0 (compatible; InspoHarvester/1.0; personal research script)"
UA_TOKEN = "InspoHarvester"  # product token that robots.txt groups are matched against


# --------------------------------------------------------------------------- errors
class FetchError(RuntimeError):
    def __init__(self, url: str, status: int, msg: str = ""):
        super().__init__(f"{url} -> {status or 'ERR'} {msg}".strip())
        self.url, self.status = url, status


class Blocked(FetchError):
    """401/403/429/503 that persisted - the site is refusing this client."""


class RobotsDenied(FetchError):
    """robots.txt forbids the URL, or could not be read."""


@dataclass
class Response:
    url: str
    status: int
    text: str
    headers: Dict[str, str] = field(default_factory=dict)
    from_cache: bool = False


# --------------------------------------------------------------------------- transports
class RequestsTransport:
    name = "requests"

    def __init__(self, user_agent: str, timeout: float = 30.0):
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.8",
        })

    def get(self, url: str, accept: Optional[str] = None) -> Response:
        r = self.session.get(url, headers={"Accept": accept} if accept else None, timeout=self.timeout)
        if "charset" not in r.headers.get("content-type", "").lower():
            r.encoding = "utf-8"  # requests would otherwise guess ISO-8859-1 for text/*
        return Response(r.url, r.status_code, r.text, {k.lower(): v for k, v in r.headers.items()})

    def close(self) -> None:
        self.session.close()


class PlaywrightTransport:
    """Real Chromium via Playwright, for pages that need JavaScript or reject plain HTTP clients.

    This is not a stealth tool: it behaves like an ordinary browser session and does not try to
    defeat CAPTCHAs or bot challenges. Run headed (--headed) and you can pass a challenge by hand
    when prompted.
    """
    name = "playwright"

    def __init__(self, headless: bool = True, profile_dir: str = ".browser-profile", timeout: float = 45.0):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:  # pragma: no cover
            raise SystemExit("Browser mode needs Playwright:\n  pip install playwright && playwright install chromium") from exc
        self.headless = headless
        self.timeout_ms = int(timeout * 1000)
        self._pw = sync_playwright().start()
        self._ctx = self._pw.chromium.launch_persistent_context(
            profile_dir, headless=headless, viewport={"width": 1366, "height": 900})
        self._page = self._ctx.new_page()

    def get(self, url: str, accept: Optional[str] = None) -> Response:  # pragma: no cover
        resp = self._page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
        status = resp.status if resp else 0
        if status in (403, 429, 503) and not self.headless:
            input(f"\n[{status}] {url} returned a block/challenge page.\n"
                  "If you can pass it in the browser window, do that, then press Enter... ")
            status = 200  # trust the human; the parser will report if there is still nothing to parse
        try:
            self._page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            pass
        ctype = (resp.headers.get("content-type", "") if resp else "").lower()
        text = self._page.inner_text("body") if ("text/plain" in ctype or url.endswith("robots.txt")) else self._page.content()
        return Response(self._page.url, status, text, dict(resp.headers) if resp else {})

    def close(self) -> None:  # pragma: no cover
        self._ctx.close()
        self._pw.stop()


# --------------------------------------------------------------------------- polite client
@dataclass
class _Robots:
    parser: Optional[Protego] = None
    problem: Optional[str] = None  # set when robots.txt could not be read
    crawl_delay: float = 0.0


def _retry_after(headers: Dict[str, str]) -> Optional[float]:
    v = (headers.get("retry-after") or "").strip()
    return float(v) if v.isdigit() else None


class PoliteClient:
    """GET with: robots.txt enforcement, per-host throttling (+ Crawl-delay), on-disk cache, back-off."""

    def __init__(self, transport: Any = None, *, user_agent: Optional[str] = None, min_delay: float = 2.5,
                 jitter: float = 1.0, retries: int = 3, cache_dir: str = ".cache/http",
                 cache_hours: float = 12.0, respect_robots: bool = True, ignore_robots_errors: bool = False):
        self.user_agent = user_agent or os.getenv("HARVEST_USER_AGENT") or DEFAULT_UA
        self.transport = transport or RequestsTransport(self.user_agent)
        self.min_delay, self.jitter, self.retries = min_delay, jitter, retries
        self.cache_dir, self.cache_ttl = Path(cache_dir), cache_hours * 3600
        self.respect_robots, self.ignore_robots_errors = respect_robots, ignore_robots_errors
        self._robots: Dict[str, _Robots] = {}
        self._last_hit: Dict[str, float] = {}
        self._warned: set = set()

    # -- public
    def get(self, url: str, *, accept: Optional[str] = None, use_cache: bool = True) -> Response:
        if use_cache:
            hit = self._cache_read(url)
            if hit:
                return hit
        self._check_robots(url)
        resp = self._fetch(url, accept)
        if resp.status == 200:
            self._cache_write(url, resp)
        return resp

    def close(self) -> None:
        close = getattr(self.transport, "close", None)
        if close:
            close()

    def __enter__(self) -> "PoliteClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- fetching
    def _fetch(self, url: str, accept: Optional[str]) -> Response:
        last_exc: Optional[Exception] = None
        for attempt in range(self.retries + 1):
            self._throttle(url)
            try:
                resp = self.transport.get(url, accept=accept)
            except Exception as exc:  # network error, timeout, browser error
                last_exc = exc
                wait = 3 * 2 ** attempt
                log.warning("network error on %s (%s); retrying in %ss", url, exc, wait)
                time.sleep(wait)
                continue
            if resp.status in (429, 503) and attempt < self.retries:
                ra = _retry_after(resp.headers)
                wait = ra if ra is not None else 10 * 2 ** attempt
                log.warning("HTTP %s from %s; waiting %.0fs before retrying", resp.status, urlparse(url).netloc, wait)
                time.sleep(min(wait, 180))
                continue
            if resp.status in (401, 403, 429, 503):
                raise Blocked(url, resp.status, "- the site refused this client; not retrying")
            if resp.status >= 400:
                raise FetchError(url, resp.status)
            return resp
        raise FetchError(url, 0, f"network failure: {last_exc}")

    def _throttle(self, url: str) -> None:
        host = urlparse(url).netloc
        rules = self._robots.get(self._origin(url))
        delay = max(self.min_delay, rules.crawl_delay if rules else 0.0)
        gap = delay + random.uniform(0, self.jitter) if delay > 0 else 0.0
        wait = self._last_hit.get(host, 0.0) + gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last_hit[host] = time.monotonic()

    # -- robots.txt
    @staticmethod
    def _origin(url: str) -> str:
        p = urlparse(url)
        return f"{p.scheme}://{p.netloc}"

    def _load_robots(self, origin: str) -> _Robots:
        robots_url = origin + "/robots.txt"
        self._throttle(robots_url)
        try:
            r = self.transport.get(robots_url, accept="text/plain,*/*;q=0.5")
        except Exception as exc:
            return _Robots(problem=str(exc))
        if r.status == 200:
            if "<html" in r.text[:500].lower():
                return _Robots(problem="got an HTML page instead of robots.txt (probably a bot challenge)")
            parser = Protego.parse(r.text)
            return _Robots(parser=parser, crawl_delay=float(parser.crawl_delay(UA_TOKEN) or 0.0))
        if r.status in (404, 410):
            return _Robots()  # no robots.txt -> no restrictions
        return _Robots(problem=f"HTTP {r.status}")

    def _check_robots(self, url: str) -> None:
        if not self.respect_robots:
            return
        origin = self._origin(url)
        rules = self._robots.get(origin)
        if rules is None:
            rules = self._robots[origin] = self._load_robots(origin)
        if rules.problem:
            if not self.ignore_robots_errors:
                raise RobotsDenied(url, 0, f"robots.txt for {origin} could not be read ({rules.problem}), so I am not "
                                           "crawling it. If you have checked the site's rules yourself, re-run with "
                                           "--ignore-robots-errors.")
            if origin not in self._warned:
                self._warned.add(origin)
                log.warning("robots.txt unreadable for %s (%s); continuing because --ignore-robots-errors is set",
                            origin, rules.problem)
            return
        if rules.parser is not None and not rules.parser.can_fetch(url, UA_TOKEN):
            raise RobotsDenied(url, 0, "disallowed by robots.txt")

    # -- cache
    def _cache_path(self, url: str) -> Path:
        return self.cache_dir / (hashlib.sha1(url.encode("utf-8")).hexdigest() + ".json")

    def _cache_read(self, url: str) -> Optional[Response]:
        if self.cache_ttl <= 0:
            return None
        try:
            d = json.loads(self._cache_path(url).read_text("utf-8"))
        except (OSError, ValueError):
            return None
        if time.time() - d.get("fetched_at", 0) > self.cache_ttl:
            return None
        return Response(d["url"], d["status"], d["text"], d.get("headers", {}), from_cache=True)

    def _cache_write(self, url: str, resp: Response) -> None:
        if self.cache_ttl <= 0:
            return
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            self._cache_path(url).write_text(json.dumps(
                {"fetched_at": time.time(), "url": resp.url, "status": resp.status,
                 "text": resp.text, "headers": resp.headers}), "utf-8")
        except OSError as exc:
            log.debug("cache write failed: %s", exc)


# --------------------------------------------------------------------------- CLI helpers
def add_network_args(ap: argparse.ArgumentParser) -> None:
    g = ap.add_argument_group("network")
    g.add_argument("--delay", type=float, default=2.5, help="min seconds between requests to one host (default 2.5)")
    g.add_argument("--cache-hours", type=float, default=12, help="reuse cached pages this long (default 12)")
    g.add_argument("--no-cache", action="store_true")
    g.add_argument("--browser", action="store_true", help="fetch with a real Chromium (needs Playwright)")
    g.add_argument("--headed", action="store_true", help="with --browser: show the window so you can pass a challenge")
    g.add_argument("--ignore-robots-errors", action="store_true",
                   help="keep going if robots.txt can't be read (an explicit Disallow is still obeyed)")
    ap.add_argument("-v", "--verbose", action="store_true")


def make_client(args: argparse.Namespace) -> PoliteClient:
    transport = PlaywrightTransport(headless=not args.headed) if args.browser else None
    return PoliteClient(transport, min_delay=args.delay, cache_hours=0 if args.no_cache else args.cache_hours,
                        ignore_robots_errors=args.ignore_robots_errors)


def setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def parse_ymd(value: str) -> date:
    return datetime.strptime(value, "%Y-%m-%d").date()


# --------------------------------------------------------------------------- export + state
def _cell(v: Any) -> Any:
    return "; ".join(map(str, v)) if isinstance(v, (list, tuple, set)) else v


def write_csv(path: Path, rows: List[Dict[str, Any]], columns: Optional[List[str]] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cols = columns or (list(rows[0]) if rows else [])
    with path.open("w", newline="", encoding="utf-8-sig") as f:  # BOM so Excel shows accents correctly
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: _cell(r.get(k, "")) for k in cols})


def write_json(path: Path, rows: Iterable[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(list(rows), indent=2, ensure_ascii=False), "utf-8")


class SeenStore:
    """{source: {item_id: first_seen_date}} persisted as JSON."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        try:
            self.data: Dict[str, Dict[str, str]] = json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError):
            self.data = {}

    def is_new(self, source: str, item_id: str) -> bool:
        return item_id not in self.data.get(source, {})

    def mark(self, source: str, ids: Iterable[str]) -> None:
        bucket = self.data.setdefault(source, {})
        today = date.today().isoformat()
        for i in ids:
            bucket.setdefault(i, today)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True, ensure_ascii=False), "utf-8")
        tmp.replace(self.path)
