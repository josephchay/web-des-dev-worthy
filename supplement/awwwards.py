#!/usr/bin/env python3
"""Collect outstanding Awwwards winners and rank them by award tier.

Tiers (editable in AWARD_WEIGHTS): Site of the Year 100 > Site of the Month 80 > Site of the Day 60
> Honorable Mention 30; Developer Award +15; each Honors category +10.

Examples
  python awwwards.py --preset sotd --pages 5 --since 2026-01-01
  python awwwards.py --topic webgl --awards sotd,sotm --pages 10
  python awwwards.py --search "page transitions" --pages 3
  python awwwards.py --url https://www.awwwards.com/websites/gsap/ --pages 3
  python awwwards.py --from-html page1.html page2.html     # parse pages you saved from your own browser
"""
from __future__ import annotations

import argparse
import logging
import re
import sys
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlunparse

from bs4 import BeautifulSoup

from common import (Blocked, FetchError, PoliteClient, RobotsDenied, add_network_args, make_client,
                    parse_ymd, setup_logging, write_csv, write_json)

log = logging.getLogger("harvest.awwwards")

BASE = "https://www.awwwards.com"

# Listing pages taken from the site's own navigation.
PRESETS = {
    "winners": f"{BASE}/websites/",
    "sotd": f"{BASE}/websites/sites_of_the_day/",
    "sotm": f"{BASE}/websites/sites_of_the_month/",
    "soty": f"{BASE}/websites/sites_of_the_year/",
    "nominees": f"{BASE}/websites/nominees/",
    "honors": f"{BASE}/honors/winners",
}
TOPICS = {  # "By technology / style" landing pages from the site's nav
    "webgl": "/websites/webgl/", "react": "/websites/react/", "wordpress": "/websites/wordpress/",
    "shopify": "/websites/shopify/", "animation": "/websites/animation/", "scrolling": "/websites/scrolling/",
    "single-page": "/websites/single-page/", "ui-design": "/websites/ui-design/",
    "e-commerce": "/websites/e-commerce/",
}

AWARD_WEIGHTS = {"SOTY": 100, "SOTM": 80, "SOTD": 60, "HM": 30, "DEV": 15, "HONORS": 10, "NOMINEE": 0}
LABELS = {"site of the year": "SOTY", "site of the month": "SOTM", "site of the day": "SOTD",
          "honorable mention": "HM", "developer award": "DEV"}
DATED_AWARDS = ("SOTY", "SOTM", "SOTD", "HM")

# --------------------------------------------------------------------------- text patterns
MONTHS = "Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec"
DATE_FULL = rf"(?:{MONTHS})[a-z]*\.? \d{{1,2}}, \d{{4}}"   # Aug 05, 2026
DATE_MONTH = rf"(?:{MONTHS})[a-z]*\.?,? \d{{4}}"            # May, 2026  /  Apr 2025
LABEL_RX = re.compile(
    rf"(?P<label>site of the year|site of the month|site of the day|honorable mention|developer award"
    rf"|(?P<honor>[\w&/ -]{{2,40}}?) honors)(?:[\s|]+(?P<date>{DATE_FULL}|{DATE_MONTH}))?",
    re.IGNORECASE)
DATE_ONLY_RX = re.compile(rf"(?:{DATE_FULL}|{DATE_MONTH})", re.IGNORECASE)
BADGE_TOKENS = {"WEBSITE", "PRO", "DEV", "HM", "SOTD", "SOTM", "SOTY", "AH", "INT", "PROMOTED", "VOTE NOW", "NEW"}

SITE_RX = re.compile(r"^(?:https?://(?:www\.)?awwwards\.com)?/sites/([A-Za-z0-9][\w\-]*)/?(?:[?#].*)?$")
RESERVED_SEGMENTS = {"websites", "sites", "honors", "inspiration", "inspiration_search", "annual-awards", "jury",
                     "pro", "submit", "collections", "elements", "academy", "academy-plan", "courses", "directory",
                     "jobs", "market", "blog", "winner-list", "professionals", "internationals", "freelancers",
                     "agencies", "login", "register", "search", "conference"}
MAX_CARD_CHARS = 700
IGNORED_TEXT_PARENTS = {"script", "style", "noscript", "template"}


# --------------------------------------------------------------------------- model
@dataclass
class Site:
    slug: str
    title: str
    url: str
    visit_url: str = ""
    agency: str = ""
    agency_url: str = ""
    awards: List[str] = field(default_factory=list)   # e.g. ["DEV", "SOTD"]
    honors: List[str] = field(default_factory=list)   # e.g. ["No-code Honors"]
    awarded_on: str = ""                              # ISO date of the latest dated award on the card
    score: int = 0
    promoted: bool = False
    nominee: bool = False
    found_in: List[str] = field(default_factory=list)


def outstanding_score(awards: Iterable[str], honors: Iterable[str]) -> int:
    codes = set(awards) - {"HONORS"}
    return sum(AWARD_WEIGHTS.get(c, 0) for c in codes) + AWARD_WEIGHTS["HONORS"] * len(set(honors))


def parse_date(text: str) -> Optional[date]:
    t = text.replace(",", " ").replace(".", " ").replace("Sept", "Sep")
    t = " ".join(t.split())
    for fmt in ("%b %d %Y", "%B %d %Y", "%b %Y", "%B %Y"):
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            continue
    return None


# --------------------------------------------------------------------------- HTML -> cards
def _slug_of(href: str) -> Optional[str]:
    m = SITE_RX.match(href.strip())
    return m.group(1) if m else None


def _slugs_in(node: Any) -> Set[str]:
    return {s for a in node.find_all("a", href=True) if (s := _slug_of(a["href"]))}


def _visible_lines(node: Any) -> List[str]:
    """Text lines inside `node`, ignoring scripts and anything inside <nav>/<footer>."""
    out = []
    for s in node.find_all(string=True):
        if s.parent is not None and s.parent.name in IGNORED_TEXT_PARENTS:
            continue
        if s.find_parent(["nav", "footer"]) is not None:
            continue
        t = s.strip()
        if t:
            out.append(t)
    return out


def _card_container(anchor: Any) -> Any:
    """Largest ancestor that still holds exactly one site and a card-sized amount of text."""
    best = anchor
    for parent in anchor.parents:
        if parent.name in (None, "[document]", "html", "body"):
            break
        if len(_slugs_in(parent)) > 1 or len(" ".join(_visible_lines(parent))) > MAX_CARD_CHARS:
            break
        best = parent
    return best


def _is_badge_line(line: str) -> bool:
    s = line.strip()
    return s.upper() in BADGE_TOKENS or bool(LABEL_RX.fullmatch(s)) or bool(DATE_ONLY_RX.fullmatch(s))


def _profile_segment(href: str) -> Optional[str]:
    p = urlparse(href if "//" in href else BASE + "/" + href.lstrip("/"))
    if p.netloc and not p.netloc.lower().endswith("awwwards.com"):
        return None
    segs = [s for s in p.path.split("/") if s]
    if len(segs) == 1 and segs[0].lower() not in RESERVED_SEGMENTS and "." not in segs[0]:
        return segs[0]
    return None


def extract_awards(lines: List[str]) -> Tuple[List[str], Dict[str, date], List[str]]:
    codes: Dict[str, None] = {}
    dates: Dict[str, date] = {}
    honors: Dict[str, None] = {}
    for m in LABEL_RX.finditer(" | ".join(lines)):
        when = parse_date(m.group("date")) if m.group("date") else None
        if m.group("honor"):
            name = f"{m.group('honor').strip()} Honors"
            honors[name] = None
            if when:
                dates.setdefault("HONORS", when)
            continue
        code = LABELS[m.group("label").lower()]
        codes[code] = None
        if when:
            dates[code] = when
    return list(codes), dates, list(honors)


def _title(container: Any, lines: List[str], slug: str) -> str:
    for i, line in enumerate(lines[:-1]):          # text right after the WEBSITE marker
        if line.upper() == "WEBSITE" and not _is_badge_line(lines[i + 1]):
            return lines[i + 1]
    for img in container.find_all("img", alt=True):
        if img["alt"].strip():
            return img["alt"].strip()
    for h in container.find_all(["h1", "h2", "h3", "h4", "h5"]):
        if h.get_text(" ", strip=True):
            return h.get_text(" ", strip=True)
    return slug.replace("-", " ").title()


def _agency(container: Any, lines: List[str], title: str) -> Tuple[str, str]:
    for a in container.find_all("a", href=True):
        seg = _profile_segment(a["href"])
        if seg:
            return (next(iter(a.stripped_strings), "") or seg), f"{BASE}/{seg}/"
    if title in lines:
        for line in lines[lines.index(title) + 1:]:
            if not _is_badge_line(line):
                return line, ""
    return "", ""


def _visit_url(container: Any) -> str:
    for a in container.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("http://", "https://")) and not urlparse(href).netloc.lower().endswith("awwwards.com"):
            return href
    return ""


def _card_to_site(slug: str, container: Any) -> Site:
    lines = _visible_lines(container)
    codes, dates, honors = extract_awards(lines)
    title = _title(container, lines, slug)
    agency, agency_url = _agency(container, lines, title)
    dated = [dates[c] for c in DATED_AWARDS if c in dates] or ([dates["HONORS"]] if "HONORS" in dates else [])
    upper = {l.upper() for l in lines}
    nominee = "VOTE NOW" in upper and not codes and not honors
    return Site(slug=slug, title=title, url=f"{BASE}/sites/{slug}", visit_url=_visit_url(container),
                agency=agency, agency_url=agency_url, awards=codes + (["NOMINEE"] if nominee else []),
                honors=honors, awarded_on=max(dated).isoformat() if dated else "",
                score=outstanding_score(codes, honors), promoted="PROMOTED" in upper, nominee=nominee)


def parse_listing(html: str, base_url: str = BASE) -> List[Site]:
    """Turn a listing page into Site cards. Structure-agnostic: anchors to /sites/<slug> define the cards,
    and award badges are read from the visible text of each card, so class-name changes don't break it."""
    soup = BeautifulSoup(html, "html.parser")
    anchors: Dict[str, List[Any]] = {}
    for a in soup.find_all("a", href=True):
        if (slug := _slug_of(a["href"])) and a.find_parent("nav") is None:
            anchors.setdefault(slug, []).append(a)
    sites: List[Site] = []
    for slug, group in anchors.items():
        containers = [_card_container(a) for a in group]
        best = max(containers, key=lambda c: len(_visible_lines(c)))
        sites.append(_card_to_site(slug, best))
    return sites


def merge(a: Site, b: Site) -> Site:
    awards = list(dict.fromkeys(a.awards + b.awards))
    if awards != ["NOMINEE"]:
        awards = [x for x in awards if x != "NOMINEE"]
    honors = list(dict.fromkeys(a.honors + b.honors))
    a.awards, a.honors = awards, honors
    a.awarded_on = max(a.awarded_on, b.awarded_on)
    a.score = outstanding_score(awards, honors)
    a.found_in = list(dict.fromkeys(a.found_in + b.found_in))
    for attr in ("visit_url", "agency", "agency_url"):
        if not getattr(a, attr):
            setattr(a, attr, getattr(b, attr))
    a.promoted = a.promoted and b.promoted
    a.nominee = a.nominee and b.nominee
    return a


# --------------------------------------------------------------------------- crawling
@dataclass
class Target:
    label: str
    url: str


def build_targets(presets: Iterable[str] = (), topics: Iterable[str] = (), searches: Iterable[str] = (),
                  urls: Iterable[str] = ()) -> List[Target]:
    t = [Target(p, PRESETS[p]) for p in presets]
    t += [Target(f"topic:{x}", BASE + TOPICS[x]) for x in topics]
    t += [Target(f"search:{q}", f"{BASE}/inspiration_search/{quote(q, safe='')}/") for q in searches]
    t += [Target(u, u) for u in urls]
    return t


def page_url(base: str, n: int) -> str:
    if n <= 1:
        return base
    parts = urlparse(base)
    q = dict(parse_qsl(parts.query))
    q["page"] = str(n)
    return urlunparse(parts._replace(query=urlencode(q)))


def _page_older_than(cards: List[Site], since: date) -> bool:
    dated = [c for c in cards if c.awarded_on and not c.promoted]  # promoted ads can carry any date
    return bool(dated) and all(date.fromisoformat(c.awarded_on) < since for c in dated)


def crawl_target(client: PoliteClient, target: Target, *, pages: int, since: Optional[date]) -> List[Site]:
    found: Dict[str, Site] = {}
    for n in range(1, pages + 1):
        url = page_url(target.url, n)
        cards = parse_listing(client.get(url).text, url)
        for c in cards:
            c.found_in = [target.label]
        fresh = [c for c in cards if c.slug not in found]
        log.info("%-18s page %-2d %2d cards, %2d new", target.label[:18], n, len(cards), len(fresh))
        if not cards:
            if n == 1:
                log.warning("No cards on %s - blocked, empty, or the markup changed. Try --browser, or save the "
                            "page from your browser and use --from-html.", url)
            break
        if not fresh:
            break  # pagination wrapped around / ignored ?page=
        found.update({c.slug: c for c in fresh})
        if since and _page_older_than(cards, since):
            break
    return list(found.values())


def finalize(sites: Iterable[Site], *, since: Optional[date] = None, awards: Optional[Iterable[str]] = None,
             min_score: int = 0, keep_unawarded: bool = False) -> List[Dict[str, Any]]:
    wanted = {a.strip().upper() for a in awards} if awards else None
    merged: Dict[str, Site] = {}
    for s in sites:
        merged[s.slug] = merge(merged[s.slug], s) if s.slug in merged else s
    out = []
    for s in merged.values():
        if not (set(s.awards) - {"NOMINEE"} or s.honors) and not keep_unawarded:
            continue  # sidebar / "latest" widgets, nominees and other cards with no award badge
        have = set(s.awards) | ({"HONORS"} if s.honors else set())
        if wanted and not (wanted & have):
            continue
        if s.score < min_score:
            continue
        if since and s.awarded_on and date.fromisoformat(s.awarded_on) < since:
            continue
        out.append(s)
    out.sort(key=lambda s: (s.score, s.awarded_on), reverse=True)
    return [{**asdict(s), "id": s.slug} for s in out]


def collect(client: PoliteClient, targets: List[Target], *, pages: int = 5, since: Optional[date] = None,
            awards: Optional[Iterable[str]] = None, min_score: int = 0,
            keep_unawarded: Optional[bool] = None) -> List[Dict[str, Any]]:
    if keep_unawarded is None:
        keep_unawarded = any(t.label == "nominees" for t in targets)
    sites: List[Site] = []
    for t in targets:
        sites.extend(crawl_target(client, t, pages=pages, since=since))
    return finalize(sites, since=since, awards=awards, min_score=min_score, keep_unawarded=keep_unawarded)


# --------------------------------------------------------------------------- CLI
COLUMNS = ["id", "title", "score", "awards", "honors", "awarded_on", "agency", "url", "visit_url", "agency_url",
           "found_in", "promoted"]


def print_table(rows: List[Dict[str, Any]], top: int) -> None:
    for r in rows[:top]:
        print(f"{r['score']:>4}  {r['awarded_on'] or '----------'}  {'+'.join(r['awards']) or '-':<10} "
              f"{r['title'][:40]:<40} {r['agency'][:22]:<22} {r['url']}")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Collect outstanding Awwwards winners.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    g = ap.add_argument_group("what to crawl (repeatable; default: --preset sotd)")
    g.add_argument("--preset", action="append", choices=sorted(PRESETS))
    g.add_argument("--topic", action="append", choices=sorted(TOPICS))
    g.add_argument("--search", action="append", metavar="TERM", help="keyword search via /inspiration_search/<term>/")
    g.add_argument("--url", action="append", help="any Awwwards listing URL")
    g.add_argument("--from-html", nargs="+", metavar="FILE", help="parse saved HTML instead of fetching")
    f = ap.add_argument_group("filters")
    f.add_argument("--pages", type=int, default=5, help="max pages per listing (default 5)")
    f.add_argument("--since", type=parse_ymd, metavar="YYYY-MM-DD", help="drop anything awarded before this date")
    f.add_argument("--awards", help="comma list, match ANY of: sotd,sotm,soty,hm,dev,honors")
    f.add_argument("--min-score", type=int, default=0, help="e.g. 60 = Site of the Day or better")
    f.add_argument("--keep-unawarded", action="store_true", help="keep cards with no award badge (nominees)")
    o = ap.add_argument_group("output")
    o.add_argument("--out", default="output/awwwards", help="path prefix; writes .csv and .json")
    o.add_argument("--top", type=int, default=20, help="rows to print (default 20)")
    add_network_args(ap)
    args = ap.parse_args(argv)
    setup_logging(args.verbose)

    awards = args.awards.split(",") if args.awards else None
    if args.from_html:
        sites: List[Site] = []
        for path in args.from_html:
            sites.extend(parse_listing(Path(path).read_text("utf-8", errors="replace")))
        rows = finalize(sites, since=args.since, awards=awards, min_score=args.min_score,
                        keep_unawarded=args.keep_unawarded)
    else:
        targets = build_targets(args.preset or ([] if (args.topic or args.search or args.url) else ["sotd"]),
                                args.topic or [], args.search or [], args.url or [])
        try:
            with make_client(args) as client:
                rows = collect(client, targets, pages=args.pages, since=args.since, awards=awards,
                               min_score=args.min_score, keep_unawarded=args.keep_unawarded or None)
        except RobotsDenied as exc:
            print(f"\nStopped: {exc}", file=sys.stderr)
            return 2
        except Blocked as exc:
            print(f"\nStopped: {exc}\nTry --browser --headed (pass any challenge by hand), raise --delay, or save "
                  "pages from your browser and use --from-html.", file=sys.stderr)
            return 2
        except FetchError as exc:
            print(f"\nStopped: {exc}", file=sys.stderr)
            return 1

    out = Path(args.out)
    write_csv(out.with_suffix(".csv"), rows, COLUMNS)
    write_json(out.with_suffix(".json"), rows)
    print_table(rows, args.top)
    print(f"\n{len(rows)} sites -> {out.with_suffix('.csv')} / .json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
