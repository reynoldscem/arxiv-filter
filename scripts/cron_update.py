#!/usr/bin/env python3
"""Daily arXiv paper fetch + LLM filtering (Claude, falling back to Codex then OpenRouter) + ingestion.

Usage:
    python3 cron_update.py [YYYY-MM-DD] [--model MODEL]
    If no date given, uses the arXiv RSS announcement date.
"""

import fcntl
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from datetime import time as dtime

import backoff

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(SCRIPT_DIR)
CACHE_DIR = os.path.join(ROOT_DIR, "data", "cache")
DEBUG_DIR = os.path.join(ROOT_DIR, "data", "debug")
STATE_FILE = os.path.join(ROOT_DIR, "data", "last_run.json")
CLAUDE = "/home/charlie/.local/bin/claude"
CLAUDE_MODEL = "claude-sonnet-4-6"
# Fallbacks when Claude fails (e.g. out of usage): Codex, then OpenRouter.
CODEX = "/home/charlie/.local/bin/codex"
CODEX_MODEL = "gpt-6.2-sol"
OPENROUTER_MODEL = "deepseek/deepseek-v4.1-flash-1017"
OPENROUTER_KEY_FILE = os.path.expanduser("~/.secrets/arxiv-openrouter.env")
ARXIV_RSS_URL = "https://rss.arxiv.org/rss/cs.CV"
LOCK_FILE = os.path.join(ROOT_DIR, "data", "cron.lock")
# On weekdays, when the feed is stale or empty, re-check every FETCH_POLL_INTERVAL
# until FETCH_DEADLINE (local time). arXiv's feed is sometimes not filled until
# ~09:00 (seen 3 Nov 2026: dated 05:00, items at 08:49).
FETCH_POLL_INTERVAL = 15 * 60  # 15 minutes
FETCH_DEADLINE = dtime(11, 0)

# Labels of Claude batches that failed after retries in this run. A run with any
# failures ends with a FAILED line and exit 1 so the dashboard goes red.
failed_batches = []
# "label=provider" for batches answered by a fallback provider in this run.
fallback_used = []

sys.path.insert(0, os.path.join(ROOT_DIR, "app"))


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def log_separator(title):
    log(f"{'=' * 20} {title} {'=' * 20}")


def fetch_papers(target_date, force=False):
    """Fetch papers. Skip fetch if file exists unless force=True."""
    papers_file = os.path.join(CACHE_DIR, f"cs_cv_{target_date}.json")
    if not force and os.path.exists(papers_file) and os.path.getsize(papers_file) > 10:
        size = os.path.getsize(papers_file)
        log(f"Using existing {papers_file} ({size:,} bytes)")
    else:
        if force and os.path.exists(papers_file):
            log(f"Re-fetching (force=True, overwriting existing file)")
        log("Fetching papers from arXiv...")
        result = subprocess.run(
            ["python3", "fetch_arxiv_cv.py", "-o", "json", "-s", papers_file],
            cwd=SCRIPT_DIR, capture_output=True, text=True,
        )
        log(f"fetch stdout: {result.stdout.strip()}")
        if result.stderr.strip():
            log(f"fetch stderr: {result.stderr.strip()}")
        if result.returncode != 0:
            raise RuntimeError(f"fetch_arxiv_cv.py failed (exit {result.returncode})")

    with open(papers_file) as f:
        papers = json.load(f)

    if not papers:
        log(f"No papers for {target_date} (normal on weekends/holidays)")
        return []

    return papers


class ClaudeFilterError(RuntimeError):
    """Raised when claude filtering fails and should be retried."""
    pass


class LLMUnavailable(RuntimeError):
    """A provider that isn't configured; skip it without retrying."""


def _on_backoff(details):
    log(f"{details['target'].__name__}: retry #{details['tries']} after {details['wait']:.1f}s — {details['exception']}")


@backoff.on_exception(
    backoff.expo,
    (ClaudeFilterError, subprocess.TimeoutExpired),
    max_tries=3,
    on_backoff=_on_backoff,
)
def claude_filter(prompt, label="claude", json_schema=None, timeout=600):
    """Run claude --print with structured JSON output."""
    log(f"{label}: sending {len(prompt):,} chars to claude (timeout={timeout}s)...")

    cmd = [CLAUDE, "--print", "-p", prompt, "--output-format", "json"]
    if CLAUDE_MODEL:
        cmd += ["--model", CLAUDE_MODEL]
    if json_schema:
        cmd += ["--json-schema", json.dumps(json_schema)]

    result = subprocess.run(
        cmd,
        capture_output=True, text=True, cwd=ROOT_DIR,
        timeout=timeout, stdin=subprocess.DEVNULL,
    )

    log(f"{label}: exit code {result.returncode}, stdout {len(result.stdout):,} chars, stderr {len(result.stderr):,} chars")

    if result.stderr.strip():
        log(f"{label} stderr: {result.stderr[:1000]}")

    if result.returncode != 0:
        log(f"{label} stdout (first 500): {result.stdout[:500]}")
        try:
            env = json.loads(result.stdout)
            log(f"{label}: error from claude (subtype={env.get('subtype')}, "
                f"api_error_status={env.get('api_error_status')}): {str(env.get('result'))[:500]}")
        except (json.JSONDecodeError, AttributeError):
            pass
        raise ClaudeFilterError(f"{label} failed (exit {result.returncode})")

    if not result.stdout.strip():
        log(f"{label}: WARNING — empty output (raw bytes: {repr(result.stdout[:50])})")
        raise ClaudeFilterError(f"{label} returned empty output")

    # Parse the JSON envelope from --output-format json
    try:
        envelope = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        log(f"{label}: failed to parse JSON envelope: {e}")
        log(f"{label}: raw output (first 500): {result.stdout[:500]}")
        raise ClaudeFilterError(f"{label} returned invalid JSON envelope")

    # A rate limit, usage limit or API error comes back as exit 0 with the
    # message in "result" and no structured_output — don't mistake it for data.
    if envelope.get("is_error") or (json_schema and "structured_output" not in envelope):
        log(f"{label}: error from claude (is_error={envelope.get('is_error')}, "
            f"subtype={envelope.get('subtype')}, api_error_status={envelope.get('api_error_status')}): "
            f"{str(envelope.get('result'))[:500]}")
        raise ClaudeFilterError(f"{label} returned an error instead of structured output")

    # Extract the actual result
    if json_schema and "structured_output" in envelope:
        return envelope["structured_output"]
    elif "result" in envelope:
        return envelope["result"]
    else:
        log(f"{label}: unexpected envelope keys: {list(envelope.keys())}")
        raise ClaudeFilterError(f"{label} missing result in JSON envelope")


def strict_schema(schema):
    """Copy a JSON schema into OpenAI strict form: every object closed, every property required."""
    if isinstance(schema, list):
        return [strict_schema(s) for s in schema]
    if not isinstance(schema, dict):
        return schema
    out = {k: strict_schema(v) for k, v in schema.items()}
    if out.get("type") == "object" and "properties" in out:
        out["required"] = list(out["properties"])
        out["additionalProperties"] = False
    return out


@backoff.on_exception(
    backoff.expo,
    (ClaudeFilterError, subprocess.TimeoutExpired),
    max_tries=3,
    on_backoff=_on_backoff,
)
def codex_filter(prompt, label="codex", json_schema=None, timeout=600):
    """Run codex exec with a JSON output schema (first fallback)."""
    log(f"{label}: sending {len(prompt):,} chars to codex {CODEX_MODEL} (timeout={timeout}s)...")
    with tempfile.TemporaryDirectory(prefix="arxiv-codex-") as tmp:
        out_file = os.path.join(tmp, "out.json")
        cmd = [CODEX, "exec", "--ephemeral", "--skip-git-repo-check", "-s", "read-only",
               "-m", CODEX_MODEL, "-C", tmp, "-o", out_file]
        if json_schema:
            schema_file = os.path.join(tmp, "schema.json")
            with open(schema_file, "w") as f:
                json.dump(strict_schema(json_schema), f)
            cmd += ["--output-schema", schema_file]
        cmd.append("-")
        result = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout)
        log(f"{label}: codex exit code {result.returncode}")
        output = ""
        if os.path.exists(out_file):
            with open(out_file) as f:
                output = f.read()
    if result.returncode != 0 or not output.strip():
        log(f"{label}: codex stderr (last 800): {result.stderr[-800:]}")
        raise ClaudeFilterError(f"{label} codex failed (exit {result.returncode})")
    try:
        return json.loads(output) if json_schema else output
    except json.JSONDecodeError:
        log(f"{label}: codex output not JSON (first 500): {output[:500]}")
        raise ClaudeFilterError(f"{label} codex returned invalid JSON")


def openrouter_key():
    """This project's own OpenRouter key, or None if it hasn't been set up."""
    try:
        with open(OPENROUTER_KEY_FILE) as f:
            for line in f:
                key, _, value = line.strip().partition("=")
                if key == "OPENROUTER_API_KEY" and value:
                    return value.strip().strip('"\'')
    except FileNotFoundError:
        pass
    return None


@backoff.on_exception(
    backoff.expo,
    (ClaudeFilterError, urllib.error.URLError, TimeoutError),
    max_tries=3,
    on_backoff=_on_backoff,
)
def openrouter_filter(prompt, label="openrouter", json_schema=None, timeout=600):
    """Call OpenRouter chat completions with a strict JSON schema (second fallback)."""
    key = openrouter_key()
    if not key:
        raise LLMUnavailable(f"no OpenRouter key in {OPENROUTER_KEY_FILE}")
    log(f"{label}: sending {len(prompt):,} chars to openrouter {OPENROUTER_MODEL} (timeout={timeout}s)...")
    body = {"model": OPENROUTER_MODEL, "messages": [{"role": "user", "content": prompt}]}
    if json_schema:
        body["response_format"] = {"type": "json_schema", "json_schema": {
            "name": "result", "strict": True, "schema": strict_schema(json_schema)}}
        body["provider"] = {"require_parameters": True}
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions", data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                 "X-Title": "arxiv-filter"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as e:
        detail = e.read()[:500].decode(errors="replace")
        log(f"{label}: openrouter HTTP {e.code}: {detail}")
        raise ClaudeFilterError(f"{label} openrouter HTTP {e.code}")
    try:
        content = data["choices"][0]["message"]["content"]
        return json.loads(content) if json_schema else content
    except (KeyError, IndexError, TypeError, json.JSONDecodeError):
        log(f"{label}: unexpected openrouter response (first 500): {json.dumps(data)[:500]}")
        raise ClaudeFilterError(f"{label} openrouter returned no usable output")


LLM_PROVIDERS = [("claude", claude_filter), ("codex", codex_filter), ("openrouter", openrouter_filter)]


def llm_filter(prompt, label="llm", json_schema=None, timeout=600):
    """Try Claude, then Codex, then OpenRouter; each provider gets its own retries."""
    errors = []
    for name, fn in LLM_PROVIDERS:
        try:
            result = fn(prompt, label=label, json_schema=json_schema, timeout=timeout)
        except Exception as e:
            log(f"{label}: {name} unavailable — {e}")
            errors.append(f"{name}: {e}")
            continue
        if errors:
            log(f"{label}: FALLBACK — answered by {name} after {'; '.join(errors)}")
            fallback_used.append(f"{label}={name}")
        return result
    raise ClaudeFilterError(f"{label}: all providers failed ({'; '.join(errors)})")


# JSON schemas for structured output

STAGE1_SCHEMA = {
    "type": "object",
    "properties": {
        "candidate_ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": "arXiv IDs of candidate papers worth reading abstracts for",
        }
    },
    "required": ["candidate_ids"],
}

STAGE2_PAPER_SCHEMA = {
    "type": "object",
    "properties": {
        "papers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "arxiv_id": {"type": "string"},
                    "title": {"type": "string"},
                    "authors": {"type": "array", "items": {"type": "string"}},
                    "abstract": {"type": "string"},
                    "categories": {"type": "array", "items": {"type": "string"}},
                    "published": {"type": "string"},
                    "pdf_url": {"type": "string"},
                    "abs_url": {"type": "string"},
                    "comment": {"type": "string"},
                    "relevance_tier": {"type": "string", "enum": ["high", "moderate"]},
                    "relevance_summary": {"type": "string"},
                },
                "required": ["arxiv_id", "title", "authors", "abstract", "published",
                             "pdf_url", "abs_url", "relevance_tier", "relevance_summary"],
            },
        }
    },
    "required": ["papers"],
}


STAGE1_BATCH_SIZE = 200


def _stage1_batch(batch, batch_idx, month_prefix, criteria):
    """Scan titles for a single batch. Runs in a thread."""
    label = f"stage1[{batch_idx}]"
    title_lines = "\n".join(
        f"{p['arxiv_id']}  {p['title']}  (published: {p.get('published', '?')})"
        for p in batch
    )
    prompt = (
        f"Here are the filter criteria:\n\n{criteria}\n\n"
        f"--- PAPERS ---\n{title_lines}\n\n"
        f"Return candidate arxiv_id strings for papers worth reading the abstract of. "
        f"Exclude revisions (ID prefix must be {month_prefix}). "
        f"Be generous — include anything that could plausibly be relevant. "
        f"Only exclude papers clearly outside the criteria. "
        f"A second stage will read abstracts and make the final call."
    )
    result = llm_filter(prompt, label=label, json_schema=STAGE1_SCHEMA)
    return result["candidate_ids"]


def split_batches(items, max_size):
    """Split items into evenly sized batches of at most max_size (order not preserved)."""
    if not items:
        return []
    n_batches = math.ceil(len(items) / max_size)
    return [items[i::n_batches] for i in range(n_batches)]


def stage1_candidates(papers, target_date, criteria):
    """Stage 1: scan titles, return candidate IDs (batched + parallel)."""
    month_prefix = target_date.replace("-", "")[2:6]  # e.g. "2603"

    batches = split_batches(papers, STAGE1_BATCH_SIZE)
    log(f"stage1: scanning {len(papers)} papers in {len(batches)} batch(es)...")

    all_candidates = []
    if len(batches) == 1:
        all_candidates = _stage1_batch(batches[0], 0, month_prefix, criteria)
    else:
        with ThreadPoolExecutor(max_workers=len(batches)) as pool:
            futures = {
                pool.submit(_stage1_batch, batch, i, month_prefix, criteria): i
                for i, batch in enumerate(batches)
            }
            for future in as_completed(futures):
                batch_idx = futures[future]
                try:
                    batch_ids = future.result()
                    log(f"stage1[{batch_idx}]: returned {len(batch_ids)} candidates")
                    all_candidates.extend(batch_ids)
                except Exception as e:
                    log(f"stage1[{batch_idx}]: FAILED — {e}")
                    failed_batches.append(f"stage1[{batch_idx}]")
                    log(traceback.format_exc())

    # Save for debugging
    candidates_file = os.path.join(DEBUG_DIR, f"candidates_{target_date}.json")
    with open(candidates_file, "w") as f:
        json.dump({"candidate_ids": all_candidates}, f, indent=2)
    log(f"stage1: raw output saved to {candidates_file}")

    log(f"stage1: {len(all_candidates)} candidates: {all_candidates}")
    return all_candidates


STAGE2_BATCH_SIZE = 12  # Max candidates per batch


def _stage2_batch(batch, batch_idx, criteria):
    """Filter a single batch of candidates. Runs in a thread."""
    label = f"stage2[{batch_idx}]"
    prompt = (
        f"Here are the filter criteria:\n\n{criteria}\n\n"
        f"--- CANDIDATE PAPERS (full details) ---\n{json.dumps(batch, indent=2)}\n\n"
        f"Select the relevant papers. For each, include all fields from the input "
        f"plus relevance_tier (high/moderate) and relevance_summary (one line). "
        f"Exclude revisions."
    )
    result = llm_filter(prompt, label=label, json_schema=STAGE2_PAPER_SCHEMA, timeout=600)
    return result["papers"]


def stage2_filter(papers, candidate_ids, criteria, save_tag):
    """Stage 2: read candidate abstracts, produce final filtered list (batched)."""
    selected = [p for p in papers if p["arxiv_id"] in candidate_ids]
    missing = set(candidate_ids) - {p["arxiv_id"] for p in selected}
    if missing:
        log(f"stage2: WARNING — {len(missing)} candidate IDs not found in papers: {missing}")

    if not selected:
        log("stage2: no candidates to filter")
        return []

    batches = split_batches(selected, STAGE2_BATCH_SIZE)
    log(f"stage2: filtering {len(selected)} candidates in {len(batches)} batch(es)...")

    all_papers = []
    if len(batches) == 1:
        all_papers = _stage2_batch(batches[0], 0, criteria)
    else:
        with ThreadPoolExecutor(max_workers=len(batches)) as pool:
            futures = {
                pool.submit(_stage2_batch, batch, i, criteria): i
                for i, batch in enumerate(batches)
            }
            for future in as_completed(futures):
                batch_idx = futures[future]
                try:
                    batch_papers = future.result()
                    log(f"stage2[{batch_idx}]: returned {len(batch_papers)} papers")
                    all_papers.extend(batch_papers)
                except Exception as e:
                    log(f"stage2[{batch_idx}]: FAILED — {e}")
                    failed_batches.append(f"stage2[{batch_idx}]")
                    log(traceback.format_exc())

    # Save for debugging
    raw_file = os.path.join(DEBUG_DIR, f"stage2_raw_{save_tag}.json")
    with open(raw_file, "w") as f:
        json.dump({"papers": all_papers}, f, indent=2)
    log(f"stage2: raw output saved to {raw_file}")

    return all_papers


def ingest(ingest_date, filtered):
    """Write filtered papers straight to the database."""
    from models import init_db, insert_papers

    init_db()
    new, updated = insert_papers(filtered, ingest_date)
    log(f"Ingested for {ingest_date}: {new} new, {updated} updated")
    return new, updated


def get_arxiv_announcement_date():
    """Get the announcement date from the arXiv RSS feed.

    arXiv announces papers Sun-Thu at 20:00 ET. The RSS pubDate reflects
    the announcement date (e.g. "Mon, 9 Mar 2026"), which is what arXiv
    shows on its /list/cs.CV/recent page.
    """
    try:
        with urllib.request.urlopen(ARXIV_RSS_URL, timeout=15) as resp:
            xml_data = resp.read().decode("utf-8")
        root = ET.fromstring(xml_data)
        # pubDate is on the channel, e.g. "Tue, 10 Mar 2026 00:00:00 -0400"
        pub_date = root.find(".//channel/pubDate")
        if pub_date is not None and pub_date.text:
            # Parse "Tue, 10 Mar 2026 00:00:00 -0400" → "2026-03-10"
            match = re.search(r"(\d{1,2})\s+(\w+)\s+(\d{4})", pub_date.text)
            if match:
                dt = datetime.strptime(
                    f"{match.group(1)} {match.group(2)} {match.group(3)}", "%d %b %Y"
                )
                return dt.strftime("%Y-%m-%d")
    except Exception as e:
        log(f"WARNING: could not get RSS pubDate: {e}")
    return None


def load_last_run():
    """Return {"announcement_date", "ingest_date"} of the last cron ingest, or {}."""
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_last_run(announcement_date, ingest_date, paper_ids=()):
    with open(STATE_FILE, "w") as f:
        json.dump({"announcement_date": announcement_date, "ingest_date": ingest_date,
                   "paper_ids": sorted(paper_ids)}, f)


def repeats_last_run(papers, ingest_date, last_run):
    """True if every fetched paper was already in a feed we ingested on an earlier day.

    arXiv sometimes re-dates the feed before refilling it (seen 10 Nov 2026: dated
    05:00, still the previous day's papers until 08:33), so the date alone can't tell.
    """
    previous = set(last_run.get("paper_ids") or [])
    if not previous or not papers or last_run.get("ingest_date", "") >= ingest_date:
        return False
    return {p["arxiv_id"] for p in papers} <= previous


def next_poll_time(now, interval=FETCH_POLL_INTERVAL, deadline=FETCH_DEADLINE):
    """When to re-check the feed, or None if that would be past today's deadline."""
    nxt = now + timedelta(seconds=interval)
    if nxt > datetime.combine(now.date(), deadline):
        return None
    return nxt


def wait_for_next_poll(reason):
    """Sleep until the next poll. Returns False once the deadline has passed."""
    nxt = next_poll_time(datetime.now())
    if nxt is None:
        log(f"{reason} — giving up (past {FETCH_DEADLINE.strftime('%H:%M')} deadline)")
        return False
    log(f"{reason} — re-checking at {nxt.strftime('%H:%M')}")
    time.sleep(max(0, (nxt - datetime.now()).total_seconds()))
    return True


def acquire_lock():
    """Take an exclusive lock so overlapping cron runs don't both filter and ingest."""
    fh = open(LOCK_FILE, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    return fh


def is_stale_feed(announcement_date, ingest_date, last_run):
    """True if the feed still shows an announcement we already ingested on an
    earlier day, i.e. arXiv hasn't published the next batch yet. Re-runs on the
    same day are allowed through so late-arriving papers get picked up."""
    return (
        bool(last_run)
        and last_run.get("announcement_date") == announcement_date
        and last_run.get("ingest_date", "") < ingest_date
    )


def main():
    global CLAUDE_MODEL

    # Parse --model flag if present
    args = sys.argv[1:]
    if "--model" in args:
        idx = args.index("--model")
        CLAUDE_MODEL = args[idx + 1]
        args = args[:idx] + args[idx + 2:]
        log(f"Using Claude model: {CLAUDE_MODEL}")

    explicit_date = len(args) > 0
    if explicit_date:
        # Backfill mode: fetch and ingest under the given date
        target_date = args[0]
        ingest_date = target_date
    else:
        # Cron mode: fetch by arXiv's announcement date, but ingest under today's
        # date so "today in the app" = "what we fetched today"
        target_date = get_arxiv_announcement_date() or date.today().isoformat()
        ingest_date = date.today().isoformat()

    os.makedirs(CACHE_DIR, exist_ok=True)
    os.makedirs(DEBUG_DIR, exist_ok=True)

    log_separator(f"arXiv update for {target_date} (ingesting as {ingest_date})")

    # Load filter criteria
    criteria_path = os.path.join(ROOT_DIR, "filter_criteria.md")
    with open(criteria_path) as f:
        criteria = f.read()
    log(f"Filter criteria loaded ({len(criteria):,} chars)")

    # The RSS is often still showing yesterday's announcement at 04:00. If we've
    # already ingested that announcement on an earlier day, wait for the feed to
    # update (weekdays) rather than re-filtering the same papers.
    if not explicit_date:
        last_run = load_last_run()
        if is_stale_feed(target_date, ingest_date, last_run):
            log(f"Feed still shows {target_date}, already ingested on {last_run['ingest_date']}")
            if datetime.now().weekday() < 5:
                while wait_for_next_poll("Stale feed"):
                    target_date = get_arxiv_announcement_date() or date.today().isoformat()
                    if not is_stale_feed(target_date, ingest_date, last_run):
                        log(f"Feed updated: now {target_date}")
                        break
            if is_stale_feed(target_date, ingest_date, last_run):
                log_separator("Complete (feed not updated)")
                return

    # 1. Fetch — always re-fetch in automatic mode (cron) since the RSS
    # may have updated since the last run with the same date
    log_separator("Stage 0: Fetch")
    papers = fetch_papers(target_date, force=not explicit_date)
    log(f"Total papers fetched: {len(papers)}")
    last_run = {} if explicit_date else load_last_run()

    def feed_not_ready(papers):
        if not papers:
            return "0 papers on a weekday"
        if repeats_last_run(papers, ingest_date, last_run):
            return f"Feed dated {target_date} still holds the papers ingested on {last_run['ingest_date']}"
        return None

    # arXiv publishes Sun-Thu, so weekday fetches (Mon-Fri) should have papers.
    # If we get 0 on a weekday, the feed is probably not filled yet — keep polling
    # until FETCH_DEADLINE.
    # Check the *current* day, not the RSS date — on Monday morning the RSS may
    # still show Sunday's (empty) date if the feed hasn't updated yet.
    # The same applies when the feed has a new date but still holds the papers we
    # ingested on an earlier day.
    if feed_not_ready(papers) and not explicit_date:
        today_weekday = datetime.now().weekday()  # 0=Mon
        is_weekday = today_weekday < 5  # Sat=5, Sun=6
        if is_weekday:
            while True:
                reason = feed_not_ready(papers)
                if not reason:
                    break
                if not wait_for_next_poll(reason):
                    break
                # Re-check RSS date in case it updated during the wait
                target_date = get_arxiv_announcement_date() or date.today().isoformat()
                papers = fetch_papers(target_date, force=True)
                log(f"Re-check: fetched {len(papers)} papers (date: {target_date})")

    if not papers:
        log_separator("Complete (no papers)")
        return
    if feed_not_ready(papers):
        log_separator("Complete (feed not updated)")
        return

    # 2. Stage 1: title scan
    log_separator("Stage 1: Title scan")
    candidate_ids = stage1_candidates(papers, target_date, criteria)
    log(f"Candidates after stage 1: {len(candidate_ids)}")

    # 3. Stage 2: abstract filter
    log_separator("Stage 2: Abstract filter")
    filtered = stage2_filter(papers, candidate_ids, criteria, save_tag=target_date)

    filtered_file = os.path.join(DEBUG_DIR, f"filtered_{target_date}.json")
    with open(filtered_file, "w") as f:
        json.dump(filtered, f, indent=2)

    log(f"Final papers: {len(filtered)}")
    for p in filtered:
        tier = p.get("relevance_tier", "?")
        log(f"  [{tier.upper()}] {p.get('arxiv_id', '?')} — {p.get('title', '?')}")

    # 4. Ingest
    log_separator("Stage 3: Ingest")
    ingest(ingest_date, filtered)
    # Only mark this announcement done if filtering fully worked, so a later
    # run (even tomorrow's 04:00 on a stale feed) retries it
    if not explicit_date and not failed_batches:
        save_last_run(target_date, ingest_date, [p["arxiv_id"] for p in papers])

    # 5. Fetch thumbnails for papers with project pages
    log_separator("Stage 4: Thumbnails")
    try:
        from fetch_thumbnails import fetch_all_missing
        count = fetch_all_missing()
        log(f"Thumbnails fetched: {count}")
    except Exception as e:
        log(f"Thumbnail fetch failed (non-fatal): {e}")
        log(traceback.format_exc())

    # Coverage summary for today's batch
    log_separator("Coverage")
    try:
        from models import get_db
        conn = get_db()
        total = conn.execute("SELECT COUNT(*) FROM papers WHERE date_added = ?", (ingest_date,)).fetchone()[0]
        thumbs = conn.execute("SELECT COUNT(*) FROM papers WHERE date_added = ? AND thumbnail IS NOT NULL", (ingest_date,)).fetchone()[0]
        code = conn.execute("SELECT COUNT(*) FROM papers WHERE date_added = ? AND code_url IS NOT NULL", (ingest_date,)).fetchone()[0]
        no_thumb = conn.execute(
            "SELECT arxiv_id, title FROM papers WHERE date_added = ? AND thumbnail IS NULL", (ingest_date,)
        ).fetchall()
        conn.close()
        log(f"Thumbnails: {thumbs}/{total} ({100*thumbs//total if total else 0}%)")
        log(f"Code URLs:  {code}/{total} ({100*code//total if total else 0}%)")
        for row in no_thumb:
            log(f"  missing thumb: {row['arxiv_id']} — {row['title']}")
    except Exception as e:
        log(f"Coverage check failed: {e}")

    if fallback_used:
        log(f"Fallback providers used: {', '.join(sorted(fallback_used))}")
    if failed_batches:
        log_separator(f"FAILED ({len(failed_batches)} filter batch(es): {', '.join(sorted(failed_batches))})")
        sys.exit(1)
    log_separator("Complete")


if __name__ == "__main__":
    lock = acquire_lock()
    if lock is None:
        log("Another update is still running (lock held) — skipping this run")
        sys.exit(0)
    try:
        main()
    except Exception as e:
        log(f"FATAL ERROR: {e}")
        log(traceback.format_exc())
        sys.exit(1)
