#!/usr/bin/env python3
"""Find standout Codrops tutorials/articles (public RSS feeds) and demo repos (GitHub API).

Examples
  python codrops.py posts --pages 10 --keywords webgl,gsap,three.js
  python codrops.py posts --category tutorials --since 2026-01-01 --stars
  python codrops.py repos --org codrops --min-stars 100
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import requests
from bs4 import BeautifulSoup

from common import (FetchError, PoliteClient, RobotsDenied, Blocked, add_network_args, make_client, parse_ymd,
                    setup_logging, write_csv, write_json)

log = logging.getLogger("harvest.codrops")

BLOG = "https://tympanus.net/codrops/"
NS = {"content": "http://purl.org/rss/1.0/modules/content/", "dc": "http://purl.org/dc/elements/1.1/"}
GH_RX = re.compile(r"https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", re.I)
GH_NOT_OWNERS = {"sponsors", "orgs", "features", "marketplace", "topics", "about", "pricing", "enterprise", "login",
                 "settings", "collections", "trending", "explore", "apps", "security", "site", "contact"}
APPEARED_FIRST_RX = re.compile(r"\s*The post .{0,300}? appeared first on Codrops\s*\.?\s*$", re.S)


# --------------------------------------------------------------------------- feed parsing
def _text(html: str) -> str:
    return BeautifulSoup(html or "", "html.parser").get_text(" ", strip=True)


def _iso(pub: Optional[str]) -> str:
    try:
        return parsedate_to_datetime(pub or "").astimezone(timezone.utc).date().isoformat()
    except (TypeError, ValueError):
        return ""


def github_repos(html: str, limit: int = 5) -> List[str]:
    seen: Dict[str, None] = {}
    for owner, repo in GH_RX.findall(html or ""):
        repo = re.sub(r"\.git$", "", repo).rstrip(".")
        if owner.lower() in GH_NOT_OWNERS or not repo:
            continue
        seen.setdefault(f"{owner}/{repo}", None)
    return list(seen)[:limit]


def parse_feed(xml_text: str) -> List[Dict[str, Any]]:
    try:
        root = ET.fromstring(xml_text.lstrip("\ufeff \t\r\n").encode("utf-8"))
    except ET.ParseError as exc:
        raise ValueError(f"not valid XML ({exc}) - blocked page or changed feed?") from exc
    posts = []
    for it in root.iterfind("./channel/item"):
        link = (it.findtext("link") or "").strip()
        body_html = it.findtext("content:encoded", namespaces=NS) or ""
        summary = APPEARED_FIRST_RX.sub("", _text(it.findtext("description") or ""))
        terms = [c.text.strip() for c in it.findall("category") if c.text and c.text.strip()]
        posts.append({
            "id": link or (it.findtext("guid") or "").strip(),
            "title": (it.findtext("title") or "").strip(),
            "url": link,
            "published": _iso(it.findtext("pubDate")),
            "author": (it.findtext("dc:creator", namespaces=NS) or "").strip(),
            "terms": terms,   # WordPress puts categories first, then tags, in <category>
            "summary": summary[:400],
            "github_repos": github_repos(body_html or it.findtext("description") or ""),
            "_body": _text(body_html)[:20000],
        })
    return posts


def fetch_posts(client: PoliteClient, *, category: Optional[str] = None, pages: int = 5,
                since: Optional[date] = None) -> List[Dict[str, Any]]:
    base = f"{BLOG}category/{category}/feed/" if category else f"{BLOG}feed/"
    posts: List[Dict[str, Any]] = []
    seen: set = set()
    for n in range(1, pages + 1):
        url = base if n == 1 else f"{base}?paged={n}"
        try:
            resp = client.get(url, accept="application/rss+xml, application/xml;q=0.9, */*;q=0.5")
        except FetchError as exc:
            if exc.status == 404 and n > 1:
                break  # ran past the last page
            raise
        try:
            batch = parse_feed(resp.text)
        except ValueError as exc:
            raise FetchError(url, resp.status, str(exc)) from exc
        fresh = [p for p in batch if p["id"] not in seen]
        log.info("%-14s feed page %-2d %2d items, %2d new", category or "all", n, len(batch), len(fresh))
        if not fresh:
            break
        seen.update(p["id"] for p in fresh)
        posts.extend(fresh)
        if since and all(p["published"] and date.fromisoformat(p["published"]) < since for p in batch):
            break
    return posts


# --------------------------------------------------------------------------- GitHub
class GitHub:
    API = "https://api.github.com"

    def __init__(self, token: Optional[str] = None, cache_file: str = ".cache/github.json", ttl_hours: float = 24):
        self.s = requests.Session()
        self.s.headers.update({"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                               "User-Agent": "InspoHarvester"})
        token = token or os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
        if token:
            self.s.headers["Authorization"] = f"Bearer {token}"
        self.exhausted = False
        self._file, self._ttl = Path(cache_file), ttl_hours * 3600
        try:
            self._cache: Dict[str, Any] = json.loads(self._file.read_text("utf-8"))
        except (OSError, ValueError):
            self._cache = {}

    def _get(self, path: str, params: Optional[dict] = None) -> Optional[requests.Response]:
        if self.exhausted:
            return None
        r = self.s.get(self.API + path, params=params, timeout=20)
        if r.status_code in (403, 429):
            self.exhausted = True
            log.warning("GitHub API limit hit (%s). Set GITHUB_TOKEN for 5,000 requests/hour. Skipping further lookups.",
                        r.headers.get("x-ratelimit-remaining", "?") + " left")
            return None
        return r

    def repo(self, full_name: str) -> Optional[Dict[str, Any]]:
        hit = self._cache.get(full_name)
        if hit and time.time() - hit["t"] < self._ttl:
            return hit["data"]
        r = self._get(f"/repos/{full_name}")
        if r is None:
            return None
        data = None
        if r.status_code == 200:
            j = r.json()
            data = {"stars": j["stargazers_count"], "url": j["html_url"], "pushed_at": (j.get("pushed_at") or "")[:10]}
        self._cache[full_name] = {"t": time.time(), "data": data}
        return data

    def org_repos(self, org: str, kind: str = "orgs") -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        page = 1
        while True:
            r = self._get(f"/{kind}/{org}/repos", {"per_page": 100, "page": page, "type": "public"})
            if r is None:
                break
            if r.status_code == 404 and kind == "orgs":
                return self.org_repos(org, "users")
            r.raise_for_status()
            batch = r.json()
            out.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return out

    def save(self) -> None:
        try:
            self._file.parent.mkdir(parents=True, exist_ok=True)
            self._file.write_text(json.dumps(self._cache), "utf-8")
        except OSError:
            pass


# --------------------------------------------------------------------------- selection + scoring
def keyword_regex(keywords: Iterable[str]) -> Optional["re.Pattern[str]"]:
    kws = sorted({k.strip() for k in keywords if k and k.strip()}, key=len, reverse=True)
    return re.compile(r"(?<!\w)(?:" + "|".join(re.escape(k) for k in kws) + r")(?!\w)", re.I) if kws else None


def score_post(matched: List[str], stars: int) -> float:
    return round(10 * len(matched) + (5 * math.log10(1 + stars) if stars else 0), 1)


def select_posts(posts: List[Dict[str, Any]], *, keywords: Iterable[str] = (), categories: Iterable[str] = (),
                 since: Optional[date] = None, deep: bool = False, gh: Optional[GitHub] = None,
                 min_stars: int = 0) -> List[Dict[str, Any]]:
    rx = keyword_regex(keywords)
    cats = {c.strip().lower() for c in categories if c.strip()}
    out = []
    for p in posts:
        if since and p["published"] and date.fromisoformat(p["published"]) < since:
            continue
        if cats and not (cats & {t.lower() for t in p["terms"]}):
            continue
        hay = " ".join([p["title"], " ".join(p["terms"]), p["summary"]] + ([p["_body"]] if deep else []))
        matched = sorted({m.group(0).lower() for m in rx.finditer(hay)}) if rx else []
        if rx and not matched:
            continue
        stars = 0
        if gh is not None and p["github_repos"]:
            infos = [gh.repo(r) for r in p["github_repos"][:2]]
            stars = max([i["stars"] for i in infos if i] or [0])
        if stars < min_stars:
            continue
        out.append({**{k: v for k, v in p.items() if k != "_body"}, "matched_keywords": matched, "stars": stars,
                    "score": score_post(matched, stars)})
    out.sort(key=lambda r: (r["score"], r["published"]), reverse=True)
    return out


def collect_posts(client: PoliteClient, *, categories_feeds: Iterable[Optional[str]] = (None,), pages: int = 5,
                  since: Optional[date] = None, keywords: Iterable[str] = (), categories: Iterable[str] = (),
                  deep: bool = False, gh: Optional[GitHub] = None, min_stars: int = 0) -> List[Dict[str, Any]]:
    posts: Dict[str, Dict[str, Any]] = {}
    for feed in categories_feeds:
        for p in fetch_posts(client, category=feed, pages=pages, since=since):
            posts.setdefault(p["id"], p)
    return select_posts(list(posts.values()), keywords=keywords, categories=categories, since=since, deep=deep,
                        gh=gh, min_stars=min_stars)


def collect_repos(gh: GitHub, org: str, *, min_stars: int = 0, include_forks: bool = False,
                  top: int = 0) -> List[Dict[str, Any]]:
    rows = []
    raw = gh.org_repos(org)
    if not raw and getattr(gh, "exhausted", False):
        raise FetchError(f"{GitHub.API}/orgs/{org}/repos", 403,
                         "- GitHub rate limit reached (60 requests/hour without a token). Set GITHUB_TOKEN and retry.")
    for r in raw:
        if (r.get("fork") and not include_forks) or r["stargazers_count"] < min_stars:
            continue
        rows.append({"id": r["full_name"], "name": r["name"], "url": r["html_url"], "stars": r["stargazers_count"],
                     "forks": r["forks_count"], "language": r.get("language") or "",
                     "pushed_at": (r.get("pushed_at") or "")[:10], "demo": r.get("homepage") or "",
                     "description": r.get("description") or "", "topics": r.get("topics") or []})
    rows.sort(key=lambda x: x["stars"], reverse=True)
    return rows[:top] if top else rows


# --------------------------------------------------------------------------- CLI
POST_COLUMNS = ["id", "title", "score", "published", "author", "terms", "matched_keywords", "stars",
                "github_repos", "url", "summary"]
REPO_COLUMNS = ["id", "name", "stars", "forks", "language", "pushed_at", "demo", "description", "topics", "url"]


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Find standout Codrops content.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("posts", help="tutorials/articles from the RSS feeds")
    p.add_argument("--pages", type=int, default=5, help="feed pages per feed (~10 posts each; default 5)")
    p.add_argument("--category", action="append", metavar="SLUG", help="read /category/<slug>/feed/ (repeatable)")
    p.add_argument("--keywords", default="", help="comma list; keep posts matching ANY (title, tags, excerpt)")
    p.add_argument("--categories", default="", help="comma list of category/tag names to require")
    p.add_argument("--since", type=parse_ymd, metavar="YYYY-MM-DD")
    p.add_argument("--deep", action="store_true", help="also match keywords in the full article text")
    p.add_argument("--stars", action="store_true", help="look up GitHub stars for repos linked in each post")
    p.add_argument("--min-stars", type=int, default=0, help="implies --stars")
    p.add_argument("--out", default="output/codrops_posts")
    p.add_argument("--top", type=int, default=20)
    add_network_args(p)
    r = sub.add_parser("repos", help="most-starred repos of a GitHub org (default: codrops)")
    r.add_argument("--org", default="codrops")
    r.add_argument("--min-stars", type=int, default=0)
    r.add_argument("--include-forks", action="store_true")
    r.add_argument("--top", type=int, default=30)
    r.add_argument("--out", default="output/codrops_repos")
    r.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    setup_logging(args.verbose)
    out = Path(args.out)

    if args.cmd == "repos":
        gh = GitHub()
        try:
            rows = collect_repos(gh, args.org, min_stars=args.min_stars, include_forks=args.include_forks, top=args.top)
        except FetchError as exc:
            print(f"\nStopped: {exc}", file=sys.stderr)
            return 1
        write_csv(out.with_suffix(".csv"), rows, REPO_COLUMNS)
        write_json(out.with_suffix(".json"), rows)
        for x in rows[:args.top]:
            print(f"{x['stars']:>6} * {x['name'][:34]:<34} {x['language'][:12]:<12} {x['demo'] or x['url']}")
        print(f"\n{len(rows)} repos -> {out.with_suffix('.csv')} / .json")
        return 0

    gh = GitHub() if (args.stars or args.min_stars) else None
    try:
        with make_client(args) as client:
            rows = collect_posts(client, categories_feeds=args.category or [None], pages=args.pages, since=args.since,
                                 keywords=args.keywords.split(","), categories=args.categories.split(","),
                                 deep=args.deep, gh=gh, min_stars=args.min_stars)
    except RobotsDenied as exc:
        print(f"\nStopped: {exc}", file=sys.stderr)
        return 2
    except Blocked as exc:
        print(f"\nStopped: {exc}", file=sys.stderr)
        return 2
    except FetchError as exc:
        print(f"\nStopped: {exc}", file=sys.stderr)
        return 1
    finally:
        if gh:
            gh.save()
    write_csv(out.with_suffix(".csv"), rows, POST_COLUMNS)
    write_json(out.with_suffix(".json"), rows)
    for x in rows[:args.top]:
        print(f"{x['score']:>5}  {x['published']}  {x['title'][:62]:<62} {','.join(x['matched_keywords'])}")
    print(f"\n{len(rows)} posts -> {out.with_suffix('.csv')} / .json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
