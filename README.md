# arxiv-filter

A personal daily arXiv paper filter. I used to manually read arXiv titles, then abstracts, and file away papers through various rough means (printing, Trello) for years. Originally I read the cv and ml lists, but eventually dropped doing both. This tool is just to cut that friction down and triage things for me. Now the signal-to-noise is higher and the UX is much better. It fetches papers from arXiv RSS (`cs.CV` by default), runs them through a two-stage Claude filter based on research interests, and serves the results in a lightweight web UI. I can favourite easily and come back to things, and it scrapes out code, an image, project page etc. when it can.

![Daily view](docs/screenshot.png)

## How it works

1. **Fetch** - pulls today's cs.CV paper IDs from the arXiv RSS feed, then fetches full metadata (title, abstract, authors) via the arXiv API.
2. **Stage 1 (title scan)** - sends all titles to Claude in batches of ~200. Claude returns candidate IDs worth reading the abstract for, based on your filter criteria.
3. **Stage 2 (abstract filter)** - sends candidate abstracts + your criteria to Claude in parallel batches. Each paper gets a relevance tier (high/moderate) and a one-line summary.
4. **Ingest** - accepted papers are inserted into a SQLite database. Thumbnails are fetched from project pages or arXiv HTML.
5. **Serve** - a Flask app serves the papers grouped by date, with favouriting, dismiss/fold, notes, and LaTeX rendering.

## Project structure

```
arxiv-filter/
  filter_criteria.md      # Your filtering criteria - edit this (see below)
  requirements.txt        # Python dependencies
  scripts/
    cron_update.py        # Main pipeline: fetch -> filter -> ingest (run daily via cron)
    cron_update.sh        # Cron wrapper (sets PATH, activates venv)
    fetch_arxiv_cv.py     # arXiv RSS + API fetcher (standalone CLI too)
    compare_models.py     # Run the filter with several models side by side
    backup_db.sh          # Daily DB backup script
    arxiv-app.service     # systemd user service unit
  app/
    arxiv_app.py          # Flask web app
    models.py             # SQLite schema + queries
    fetch_thumbnails.py   # Thumbnail scraper (project pages, arXiv HTML fallback)
    templates/            # Jinja2 templates (Alpine.js for interactivity)
    static/
      style.css
      alpine.min.js
      thumbs/             # Downloaded paper thumbnails (gitignored)
    data/
      arxiv.db            # SQLite database (gitignored, created on first run)
  tests/                  # pytest suite (run: pytest)
  data/                   # Runtime state, all gitignored
    cache/                # Raw daily fetches from arXiv
    debug/                # Per-stage filter output for debugging
    logs/                 # Cron and backup logs
```

## Setup

### Prerequisites

- Python 3.10+
- [Claude CLI](https://docs.anthropic.com/en/docs/claude-code) installed and authenticated (`claude /login`)

### Install

```bash
git clone https://github.com/reynoldscem/arxiv-filter.git
cd arxiv-filter
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### Configure

**1. Edit `filter_criteria.md`** - this is the only file you *need* to change. Describe your research interests, what topics are high/moderate/low priority, and what to exclude. Claude reads this verbatim during filtering.

**2. Update paths in scripts** - the following files have hardcoded paths you'll need to change to match your setup:

| File | What to change |
|---|---|
| `scripts/cron_update.py` | `CLAUDE` - path to your Claude CLI binary |
| `scripts/cron_update.py` | `CODEX`, `CODEX_MODEL`, `OPENROUTER_MODEL`, `OPENROUTER_KEY_FILE` - fallback providers |
| `scripts/cron_update.sh` | `PATH` and venv python path |
| `scripts/backup_db.sh` | `DB` and `BACKUP_DIR` paths |
| `scripts/arxiv-app.service` | `WorkingDirectory` and `ExecStart` paths |

**3. (Optional) Change the arXiv category** - defaults to `cs.CV`. Edit the RSS/API calls in `scripts/fetch_arxiv_cv.py` and `scripts/cron_update.py` if you want a different category.

### Run manually

```bash
# Fetch + filter + ingest today's papers
python3 scripts/cron_update.py

# Fetch a specific date
python3 scripts/cron_update.py 2026-01-15

# Use a different Claude model (default: Sonnet, set in cron_update.py)
python3 scripts/cron_update.py --model claude-haiku-4-5-20251001

# Start the web app (default: port 5713)
cd app && python3 arxiv_app.py
```

### Tests

```bash
pip install -r requirements-dev.txt
pytest
```

CI runs the suite on every push.

### Run as a service (systemd)

```bash
# Copy and edit the service file
cp scripts/arxiv-app.service ~/.config/systemd/user/
# Edit paths in the service file to match your setup
systemctl --user daemon-reload
systemctl --user enable --now arxiv-app

# Enable lingering so it runs without an active login session
loginctl enable-linger $USER
```

### Cron schedule

Add to your crontab (`crontab -e`):

```cron
# Main daily run (after arXiv RSS updates, ~04:00 local)
0 4 * * * /path/to/scripts/cron_update.sh >> /path/to/cron.log 2>&1

# Weekday catch-up runs (RSS can be stale at 04:00)
0 7 * * 1-5 /path/to/scripts/cron_update.sh >> /path/to/cron.log 2>&1
0 12 * * 1-5 /path/to/scripts/cron_update.sh >> /path/to/cron.log 2>&1
```

The pipeline is idempotent - re-running for the same date won't duplicate papers.

## Release watch

`scripts/release_watch.py` tracks chosen papers until their code and data come out.
Cron runs it at 08:30 daily through `cronrun arxiv-release-watch`, and its log is `data/logs/release_watch.log`.

```bash
PY=~/.virtualenvs/arxiv-app/bin/python3
$PY scripts/release_watch.py add 2612.16161 --notify --wants code+data --note "why"
$PY scripts/release_watch.py add-date 2026-12-11   # every paper from one day's batch
$PY scripts/release_watch.py list [--all]
$PY scripts/release_watch.py check [IDS] [--no-push]
```

Each check makes a few requests per paper, about 1 s apart: the project page, the GitHub API for linked repos (via `gh`, including the repo behind a `*.github.io` page) and Hugging Face's arXiv-linked repos.
Files in project-page repos are ignored, since they are web assets, but their text, releases and links still count.
The first check only records a baseline.
After that, any signal not seen before goes into `release_events` and appears under "Release watch" on the daily page:
- the project page going live
- code, weights or data files appearing
- a GitHub release
- a Hugging Face model, dataset or Space
- a download link
- "coming soon" text disappearing

The phone gets a push (`notify-phone`) only for data-like signals on papers marked notify.
Dataset papers about panoramas or construction scans are marked notify automatically.
A paper leaves the watch once it is fully released (code, plus data for `code+data` papers, and no "coming soon" text), or after 90 days.
The run exits 1 if any paper's check fails.

## Customising filter criteria

`filter_criteria.md` is passed directly to Claude as context. Structure it however you like - the example includes:

- **Company/research context** - a one-liner so Claude understands your perspective
- **Quality signals** - code availability, top labs, major venues
- **Primary topics** - high relevance, always include
- **Secondary topics** - moderate relevance, include if notable
- **Exclusions** - topics to always skip

Be specific about what matters to you. "3D reconstruction" is broad; "monocular depth estimation for indoor scenes" tells Claude exactly what to look for.

## Notes

- **arXiv timing**: RSS updates Sun-Thu around 20:00 ET. The feed is often stale or empty at 04:00 and sometimes not filled until ~09:00. arXiv can also re-date the feed before refilling it, so the run also treats a feed as stale when every paper in it was in the last ingested feed (`paper_ids` in `data/last_run.json`). On weekdays the run re-checks every 15 minutes until 11:00 (`FETCH_POLL_INTERVAL`, `FETCH_DEADLINE`). A lock (`data/cron.lock`) makes later cron runs skip while an earlier one is still polling. The 12:00 and 17:00 runs top up late papers.
- **Monday batches**: Weekends accumulate 500+ papers. Stage 1 splits these into parallel batches automatically.
- **Claude rate limits**: The pipeline uses `backoff` for exponential retries. If you hit session limits (429), the extra cron runs will catch up later.
- **Fallback providers**: if Claude still fails after its retries (e.g. out of usage), each batch falls back to the Codex CLI (`CODEX_MODEL`, default `gpt-6.2-sol`), then to OpenRouter (`OPENROUTER_MODEL`, default `deepseek/deepseek-v4.1-flash-1017`). OpenRouter needs `OPENROUTER_API_KEY` in `~/.secrets/arxiv-openrouter.env` and is skipped without it. The log marks fallback answers with `FALLBACK` and lists them before the final line.
- **Claude auth**: The CLI auth can expire. If you see 401 errors in the cron log, run `claude /login` manually.
- **Thumbnails**: Scraped from project pages and arXiv HTML as a fallback. Saved locally to `app/static/thumbs/` so they survive if the source goes down.

## Built with

Vibe-coded with [Claude Code](https://claude.ai/code).

## License

MIT
