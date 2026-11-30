#!/usr/bin/env python3
"""One-shot runner for scheduled use: crawl Awwwards + Codrops, then write dated CSV/JSON files and a
Markdown digest containing only items you haven't been shown before (tracked in state.json).

  python run_all.py                       # uses config.json
  python run_all.py --only codrops        # skip Awwwards (e.g. when it blocks your network)
  python run_all.py --browser --headed    # Awwwards through a real browser window
"""
from __future__ import annotations

import argparse
import copy
import json
import logging
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import awwwards
import codrops
from common import FetchError, SeenStore, add_network_args, make_client, setup_logging, write_csv, write_json

log = logging.getLogger("harvest.run")

DEFAULT_CONFIG: Dict[str, Any] = {
    "digest_max_per_section": 25,
    "awwwards": {"enabled": True, "presets": ["sotd", "sotm"], "topics": [], "searches": [], "urls": [],
                 "pages": 3, "since_days": 45, "min_score": 60, "awards": []},
    "codrops": {"enabled": True, "feed_categories": [], "pages": 5, "since_days": 60,
                "keywords": ["webgl", "webgpu", "three.js", "gsap", "shader", "glsl", "page transition",
                             "scrolltrigger", "generative"],
                "categories": [], "deep": False, "stars": False, "min_stars": 0},
    "codrops_repos": {"enabled": True, "org": "codrops", "min_stars": 100, "top": 50},
}


def load_config(path: str) -> Dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    p = Path(path)
    if p.exists():
        for section, values in json.loads(p.read_text("utf-8")).items():
            if isinstance(values, dict) and isinstance(cfg.get(section), dict):
                cfg[section].update(values)
            else:
                cfg[section] = values
    return cfg


def _since(days: Optional[int]) -> Optional[date]:
    return date.today() - timedelta(days=days) if days else None


def _link(label: str, url: str) -> str:
    return f"[{label}]({url})" if url else ""


def fmt_site(r: Dict[str, Any]) -> str:
    badges = " + ".join(r["awards"] + r["honors"])
    bits = [f"**{r['title']}**", f"{badges} ({r['awarded_on']})" if r["awarded_on"] else badges, r["agency"],
            _link("Awwwards", r["url"]), _link("site", r["visit_url"])]
    return "- " + " - ".join(b for b in bits if b)


def fmt_post(r: Dict[str, Any]) -> str:
    bits = [f"**{r['title']}**", f"{r['author']}, {r['published']}", ", ".join(r["matched_keywords"]),
            f"{r['stars']} stars" if r["stars"] else "", _link("read", r["url"])]
    return "- " + " - ".join(b for b in bits if b)


def fmt_repo(r: Dict[str, Any]) -> str:
    bits = [f"**{r['name']}**", f"{r['stars']} stars", r["language"], r["description"][:100],
            _link("repo", r["url"]), _link("demo", r["demo"])]
    return "- " + " - ".join(b for b in bits if b)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--only", choices=["awwwards", "codrops"])
    ap.add_argument("--out-dir", default="output")
    ap.add_argument("--state", default="state.json")
    ap.add_argument("--no-state", action="store_true", help="don't record what was reported")
    add_network_args(ap)
    args = ap.parse_args(argv)
    setup_logging(args.verbose)
    cfg = load_config(args.config)

    today = date.today().isoformat()
    day_dir = Path(args.out_dir) / today
    store = SeenStore(args.state)
    gh = codrops.GitHub()
    # (title, state key, rows, formatter, csv columns)
    sections: List[Tuple[str, str, List[Dict[str, Any]], Any, List[str]]] = []
    errors: Dict[str, str] = {}

    def attempt(name: str, fn: Any) -> None:
        try:
            sections.append(fn())
        except Exception as exc:  # one source failing must not sink the others
            log.error("%s failed: %s", name, exc)
            if not isinstance(exc, FetchError):
                log.debug("traceback", exc_info=True)
            errors[name] = str(exc)

    with make_client(args) as client:
        a, c, r = cfg["awwwards"], cfg["codrops"], cfg["codrops_repos"]
        if args.only in (None, "awwwards") and a["enabled"]:
            attempt("Awwwards", lambda: (
                "Awwwards winners", "awwwards",
                awwwards.collect(client, awwwards.build_targets(a["presets"], a["topics"], a["searches"], a["urls"]),
                                 pages=a["pages"], since=_since(a["since_days"]), min_score=a["min_score"],
                                 awards=a["awards"] or None),
                fmt_site, awwwards.COLUMNS))
        if args.only in (None, "codrops") and c["enabled"]:
            attempt("Codrops posts", lambda: (
                "Codrops posts", "codrops_posts",
                codrops.collect_posts(client, categories_feeds=c["feed_categories"] or [None], pages=c["pages"],
                                      since=_since(c["since_days"]), keywords=c["keywords"],
                                      categories=c["categories"], deep=c["deep"],
                                      gh=gh if (c["stars"] or c["min_stars"]) else None, min_stars=c["min_stars"]),
                fmt_post, codrops.POST_COLUMNS))
        if args.only in (None, "codrops") and r["enabled"]:
            attempt("Codrops repos", lambda: (
                "Codrops demo repos (GitHub)", "codrops_repos",
                codrops.collect_repos(gh, r["org"], min_stars=r["min_stars"], top=r["top"]),
                fmt_repo, codrops.REPO_COLUMNS))
    gh.save()

    limit = cfg["digest_max_per_section"]
    digest = [f"# Inspiration digest - {today}", ""]
    for title, key, rows, fmt, cols in sections:
        for row in rows:
            row["is_new"] = store.is_new(key, row["id"])
        new = [row for row in rows if row["is_new"]]
        write_csv(day_dir / f"{key}.csv", rows, cols + ["is_new"])
        write_json(day_dir / f"{key}.json", rows)
        digest += [f"## {title}: {len(new)} new ({len(rows)} matched)", ""]
        digest += [fmt(row) for row in new[:limit]]
        if len(new) > limit:
            digest.append(f"- ... and {len(new) - limit} more in {key}.csv")
        digest.append("")
        if not args.no_state:
            store.mark(key, [row["id"] for row in rows])
        log.info("%s: %d matched, %d new", title, len(rows), len(new))
    if errors:
        digest += ["## Problems", ""] + [f"- **{k}**: {v}" for k, v in errors.items()] + [""]
    text = "\n".join(digest)
    (day_dir / "digest.md").parent.mkdir(parents=True, exist_ok=True)
    (day_dir / "digest.md").write_text(text, "utf-8")
    (Path(args.out_dir) / "latest.md").write_text(text, "utf-8")
    if not args.no_state:
        store.save()
    print(text)
    return 1 if (errors and not sections) else 0


if __name__ == "__main__":
    sys.exit(main())
