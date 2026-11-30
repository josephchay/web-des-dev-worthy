Supplement by Claude AI (Nov 2026)

# Inspo Harvester

Collects "outstanding" work from **Awwwards** (award-winning sites) and **Codrops** (tutorials and demo repos),
ranks it, and tells you only what is new since the last run. Python 3.9+.

```bash
python -m venv .venv && source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

## Use

```bash
# Awwwards: Site of the Day / Month winners, newest first
python awwwards.py --preset sotd --pages 5 --since 2026-01-01
python awwwards.py --topic webgl --min-score 60 --pages 10     # topics: webgl react animation scrolling ...
python awwwards.py --search "page transitions" --pages 3       # keyword search
python awwwards.py --url https://www.awwwards.com/websites/gsap/ --pages 3

# Codrops: tutorials/articles from the RSS feeds, demo repos from GitHub
python codrops.py posts --pages 10 --keywords webgl,gsap,three.js
python codrops.py posts --since 2026-01-01 --keywords gsap --stars      # adds stars of repos linked in the post
python codrops.py repos --org codrops --min-stars 100                    # most-starred Codrops repos

# Everything in config.json -> output/<date>/*.csv|json + output/latest.md (new items only)
python run_all.py
```

Every command prints a ranked table and writes CSV + JSON (`--out` sets the path prefix).

## What "outstanding" means

| Source | Rule (edit in code) |
|---|---|
| Awwwards | `AWARD_WEIGHTS` in `awwwards.py`: Site of the Year 100, Month 80, Day 60, Honorable Mention 30; Developer Award +15; each Honors category +10. `--min-score 60` = Site of the Day or better. |
| Codrops posts | 10 points per keyword matched (title, tags, excerpt; `--deep` adds the full text) + 5 x log10(1 + GitHub stars). |
| Codrops repos | GitHub stars. |

## Automate

```cron
0 7 * * * cd /path/to/inspo-harvester && .venv/bin/python run_all.py >> harvest.log 2>&1
```

Task Scheduler (Windows) and launchd (macOS) work the same way. `.github/workflows/harvest.yml` runs it daily on
GitHub Actions and commits `state.json` + `output/`. Set `GITHUB_TOKEN` locally too if you use `--stars` or
`repos` (anonymous GitHub API access is 60 requests/hour).

## If something stops working

* **"robots.txt could not be read" / HTTP 403 / 429:** the script stops instead of pushing through. Options: raise
  `--delay`; run from your own machine (GitHub-hosted runners are often blocked; use `--only codrops` there);
  `--browser --headed` (needs `pip install playwright && playwright install chromium`; you can pass a challenge by hand);
  or save a listing page from your browser and run `awwwards.py --from-html page.html`.
  `--ignore-robots-errors` skips only the "couldn't read it" case, never an explicit Disallow.
* **"No cards found":** the parser keys off links to `/sites/<slug>` and the visible badge text ("Site Of The Day",
  "Honorable Mention", "Developer Award", "... Honors"), not CSS classes. If Awwwards rewords those, edit `LABELS` /
  `LABEL_RX` in `awwwards.py`. Add the saved page to `tests/fixtures/` to lock the fix in.
* Identify yourself if you like: `export HARVEST_USER_AGENT="MyScript/1.0 (me@example.com)"`.

## Notes on use

The scripts honor robots.txt, throttle (2.5 s + jitter per host), cache pages for 12 h, and keep only titles, links,
dates and short excerpts. Check each site's terms before running them regularly, keep personal-use volumes low, and
don't redistribute what you collect. Codrops marks its pages `noai`, so don't feed its content into AI training.

`pip install pytest && pytest -q` runs the parser, feed, HTTP-client and end-to-end tests (offline, fixture-based).
