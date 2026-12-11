#!/usr/bin/env python3
"""Watch papers for code / data releases.

Usage:
    release_watch.py add ARXIV_ID [...] [--notify] [--wants code|code+data] [--note TEXT]
    release_watch.py add-date YYYY-MM-DD        # watch every paper ingested that day
    release_watch.py remove ARXIV_ID [...]
    release_watch.py list [--all]
    release_watch.py check [ARXIV_ID ...]       # the daily cron job

Each check makes a few polite requests per paper: the project page, the GitHub
API for linked repos (and the repo behind a *.github.io page), and Hugging Face's
arXiv-linked repos. Signals seen are stored per paper; a signal never seen before
(page live, real code, weights, data files, a GitHub release, an HF model/dataset,
a download link, "coming soon" text gone) is recorded as a release event, which
the app shows in its daily view. Papers marked --notify also push to Charlie's
phone when data-like signals appear. A paper leaves the watch when fully released
or after WATCH_DAYS.
"""

import argparse
import base64
import html as htmllib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(SCRIPT_DIR)
sys.path.insert(0, os.path.join(ROOT_DIR, "app"))

from models import get_db, init_db  # noqa: E402

WATCH_DAYS = 90
REQUEST_PAUSE = 1.0  # seconds between requests
USER_AGENT = "arxiv-filter-release-watch/1.0 (personal paper tracker; a few requests per paper per day)"
NOTIFY_PHONE = os.path.expanduser("~/.local/bin/notify-phone")
GH = "/usr/bin/gh"
APP_URL = "https://papers.simplewalnut.com/"

COMING_SOON_RE = re.compile(
    r"coming soon|will be (?:publicly |made )?(?:released|available|open[- ]sourced)|to be released|"
    r"available soon|release(?:d)? soon|stay tuned|\[ \][^\n]{0,80}\b(?:release|code|data|weights|model)",
    re.IGNORECASE,
)
URL_RE = re.compile(r'https?://[^\s"\'<>()\[\]{}]+')
DOWNLOAD_RE = re.compile(
    r"huggingface\.co/datasets/|drive\.google\.com|dropbox\.com|onedrive\.live\.com|1drv\.ms|sharepoint\.com|"
    r"zenodo\.org/(?:record|records|doi)|figshare\.com|pan\.baidu\.com|"
    r"\.(?:zip|tar|tar\.gz|tgz|7z|h5|hdf5|ply|e57|las|laz|ifc)(?:\?|$)",
    re.IGNORECASE,
)
CODE_EXT = (".py", ".ipynb", ".cpp", ".cu", ".c", ".h", ".hpp", ".m", ".jl", ".rs")
CODE_FILES = ("requirements.txt", "setup.py", "pyproject.toml", "environment.yml")
WEIGHT_EXT = (".pth", ".pt", ".ckpt", ".safetensors", ".onnx")
DATA_EXT = (".zip", ".tar", ".tar.gz", ".tgz", ".7z", ".h5", ".hdf5", ".ply", ".e57", ".las", ".laz",
            ".ifc", ".npz", ".pcd")
MENTION_RES = {
    "panoramas": re.compile(r"panoram|\b360\s*°|equirectangular", re.IGNORECASE),
    "poses": re.compile(r"\bposes?\b|trajector|extrinsic", re.IGNORECASE),
    "point clouds": re.compile(r"point[- ]cloud|laser scan|\bTLS\b", re.IGNORECASE),
    "IFC/BIM": re.compile(r"\bIFC\b|\bBIM\b", re.IGNORECASE),
}
# Auto-notify: dataset papers about panorama depth or construction/building scans.
NOTIFY_TOPIC_RE = re.compile(
    r"panoram|\b360\b|construction|\bBIM\b|\bIFC\b|as-built|scan-to-(?:CAD|BIM)|floor ?plan|laser scan",
    re.IGNORECASE,
)
DATASET_TITLE_RE = re.compile(r"\bdataset\b|\bbenchmark\b", re.IGNORECASE)
# Signals that mean data (not just code) has appeared — these trigger phone pushes.
DATA_PREFIXES = ("data:", "hf_dataset:", "download:", "release:")
CODE_PREFIXES = ("code:", "weights:", "hf_model:", "hf_space:", "release:")


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


class CheckError(RuntimeError):
    pass


# ---------------------------------------------------------------- fetching

def http_get(url, timeout=20):
    """(status, text). status 0 = network error. Pauses after every request."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(3_000_000).decode("utf-8", errors="replace")
            return resp.status, body
    except urllib.error.HTTPError as e:
        return e.code, ""
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        log(f"    network error for {url}: {e}")
        return 0, ""
    finally:
        time.sleep(REQUEST_PAUSE)


def gh_api(path):
    """GitHub REST via the gh CLI (authenticated). None on 404; raises CheckError otherwise."""
    result = subprocess.run([GH, "api", path], capture_output=True, text=True, timeout=60)
    time.sleep(REQUEST_PAUSE)
    if result.returncode == 0:
        return json.loads(result.stdout)
    if "HTTP 404" in result.stderr or "HTTP 409" in result.stderr:  # 409 = empty repo
        return None
    raise CheckError(f"gh api {path}: {result.stderr.strip()[:200]}")


def page_text(html):
    t = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html, flags=re.S | re.I)
    return re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", t)))


def download_links(text):
    out = set()
    for u in URL_RE.findall(htmllib.unescape(text)):
        u = u.rstrip(".,;:'\"")
        if "arxiv.org" not in u and DOWNLOAD_RE.search(u):
            out.add(u)
    return out


# ---------------------------------------------------------------- links

GITHUB_REPO_RE = re.compile(r"https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)")
GITHUB_IO_RE = re.compile(r"https?://([A-Za-z0-9-]+)\.github\.io(?:/([A-Za-z0-9_.-]+))?")
HF_RE = re.compile(r"https?://huggingface\.co/(datasets/|spaces/)?([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)")


def repo_from_github_io(url):
    """owner.github.io/repo/... → owner/repo; owner.github.io/ → owner/owner.github.io."""
    m = GITHUB_IO_RE.match(url)
    if not m:
        return None
    owner, repo = m.group(1), m.group(2)
    if not repo or "." in repo and repo.endswith((".html", ".htm")):
        repo = f"{owner}.github.io"
    return f"{owner}/{repo}"


def paper_links(paper):
    """(project_urls, github repos 'owner/name') from stored URLs, abstract and comment."""
    texts = [paper.get("project_url"), paper.get("code_url"), paper.get("abstract"), paper.get("comment")]
    project_urls, repos = [], []
    for text in texts:
        for u in URL_RE.findall(text or ""):
            u = u.rstrip(".,;:'\"")
            gm = GITHUB_REPO_RE.match(u)
            if gm:
                name = f"{gm.group(1)}/{gm.group(2).removesuffix('.git')}"
                if name.lower() not in {r.lower() for r in repos}:
                    repos.append(name)
            elif "arxiv.org" not in u and "huggingface.co" not in u and u not in project_urls:
                project_urls.append(u)
    for u in project_urls:
        name = repo_from_github_io(u)
        if name and name.lower() not in {r.lower() for r in repos}:
            repos.append(name)
    return project_urls[:2], repos[:3]


# ---------------------------------------------------------------- checking

def check_repo(name):
    """Signals for one GitHub repo, or None if it doesn't exist."""
    info = gh_api(f"repos/{name}")
    if info is None:
        return None
    branch = info.get("default_branch") or "main"
    tree = gh_api(f"repos/{name}/git/trees/{branch}?recursive=1") or {}
    paths = [t["path"] for t in tree.get("tree", []) if t.get("type") == "blob"]
    # A project-page site (owner.github.io, or a repo serving index.html) holds web assets
    # (viewer .bin/.ply files, page JS), not a release: only its releases, text and links count.
    is_site = name.lower().endswith(".github.io") or "index.html" in paths
    if is_site:
        paths = []
    low = [p.lower() for p in paths]
    code = [p for p, l in zip(paths, low) if l.endswith(CODE_EXT) or os.path.basename(l) in CODE_FILES]
    weights = [p for p, l in zip(paths, low) if l.endswith(WEIGHT_EXT)]
    data = [p for p, l in zip(paths, low) if l.endswith(DATA_EXT)]
    releases = gh_api(f"repos/{name}/releases?per_page=10") or []
    readme_text = ""
    readme = gh_api(f"repos/{name}/readme")
    if readme and readme.get("content"):
        readme_text = base64.b64decode(readme["content"]).decode("utf-8", errors="replace")
    index_html = ""
    if is_site:  # a project-page repo: read the page source even if Pages is down
        idx = gh_api(f"repos/{name}/contents/index.html?ref={branch}")
        if idx and idx.get("content"):
            index_html = base64.b64decode(idx["content"]).decode("utf-8", errors="replace")
    return {
        "full_name": info.get("full_name", name),
        "is_site": is_site,
        "pushed_at": info.get("pushed_at"),
        "code_files": len(code),
        "weight_files": len(weights),
        "data_files": len(data),
        "releases": [{"tag": r.get("tag_name"), "assets": [a["name"] for a in r.get("assets", [])]}
                     for r in releases],
        "text": page_text(index_html) + " " + readme_text,
        "links": sorted(download_links(index_html + " " + readme_text)),
    }


def check_hf(arxiv_id):
    status, body = http_get(f"https://huggingface.co/api/arxiv/{arxiv_id}/repos")
    if status != 200:
        if status == 0:
            raise CheckError("huggingface unreachable")
        return {"models": [], "datasets": [], "spaces": []}
    data = json.loads(body)
    return {k: sorted(r["id"] for r in data.get(k, [])) for k in ("models", "datasets", "spaces")}


def check_paper(paper):
    """Fetch current signals for a paper. Returns a state dict (see flags())."""
    project_urls, repos = paper_links(paper)
    state = {"checked_at": datetime.now().isoformat(timespec="seconds"),
             "pages": {}, "repos": {}, "hf": {}, "coming_soon": [], "mentions": [], "text_seen": False}
    texts = []
    for url in project_urls:
        status, body = http_get(url)
        state["pages"][url] = {"status": status, "links": sorted(download_links(body))}
        if status == 200:
            texts.append(page_text(body))
    for name in repos:
        info = check_repo(name)
        if info is None:
            continue
        texts.append(info.pop("text"))
        state["repos"][info["full_name"]] = info
    state["hf"] = check_hf(paper["arxiv_id"])
    text = " ".join(t for t in texts if t.strip())
    state["text_seen"] = bool(text.strip())
    state["coming_soon"] = sorted({m.group(0).strip().lower()[:60] for m in COMING_SOON_RE.finditer(text)})[:10]
    state["mentions"] = [k for k, rx in MENTION_RES.items() if rx.search(text)]
    return state


def flags(state):
    """Set of release signals present in a state."""
    out = set()
    for url, page in state.get("pages", {}).items():
        if page["status"] == 200:
            out.add(f"page_live:{url}")
        out.update(f"download:{u}" for u in page.get("links", []))
    for name, r in state.get("repos", {}).items():
        out.add(f"repo:{name}")
        if r["code_files"]:
            out.add(f"code:{name}")
        if r["weight_files"]:
            out.add(f"weights:{name}")
        if r["data_files"]:
            out.add(f"data:{name}")
        out.update(f"release:{name}:{rel['tag']}" for rel in r.get("releases", []))
        out.update(f"download:{u}" for u in r.get("links", []))
    hf = state.get("hf", {})
    out.update(f"hf_model:{m}" for m in hf.get("models", []))
    out.update(f"hf_dataset:{d}" for d in hf.get("datasets", []))
    out.update(f"hf_space:{s}" for s in hf.get("spaces", []))
    if state.get("text_seen") and not state.get("coming_soon"):
        out.add("no_coming_soon")
    return out


def fully_released(state, wants):
    f = flags(state)
    has_code = any(x.startswith(CODE_PREFIXES) for x in f)
    has_data = any(x.startswith(DATA_PREFIXES) for x in f)
    if state.get("coming_soon"):
        return False
    return has_code and (has_data or wants != "code+data")


def describe(flag):
    kind, _, rest = flag.partition(":")
    labels = {
        "page_live": "project page is live", "repo": "GitHub repo appeared", "code": "code pushed",
        "weights": "weights in repo", "data": "data files in repo", "release": "GitHub release",
        "hf_model": "Hugging Face model", "hf_dataset": "Hugging Face dataset", "hf_space": "Hugging Face Space",
        "download": "download link", "no_coming_soon": "'coming soon' text gone",
    }
    return labels.get(kind, kind), rest


def flag_url(flag):
    kind, _, rest = flag.partition(":")
    if kind in ("page_live", "download"):
        return rest
    if kind in ("repo", "code", "weights", "data"):
        return f"https://github.com/{rest}"
    if kind == "release":
        name, _, tag = rest.rpartition(":")
        return f"https://github.com/{name}/releases/tag/{tag}"
    if kind == "hf_model":
        return f"https://huggingface.co/{rest}"
    if kind == "hf_dataset":
        return f"https://huggingface.co/datasets/{rest}"
    if kind == "hf_space":
        return f"https://huggingface.co/spaces/{rest}"
    return None


# ---------------------------------------------------------------- db

def watched(conn, ids=None, include_done=False):
    sql = """SELECT w.*, p.title, p.abstract, p.comment, p.project_url, p.code_url
             FROM release_watch w LEFT JOIN papers p ON p.arxiv_id = w.arxiv_id"""
    args = []
    clauses = []
    if not include_done:
        clauses.append("w.status = 'watching'")
    if ids:
        clauses.append(f"w.arxiv_id IN ({','.join('?' * len(ids))})")
        args += ids
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    return [dict(r) for r in conn.execute(sql + " ORDER BY w.added_at, w.arxiv_id", args)]


def default_wants_notify(paper):
    title, abstract = paper.get("title") or "", paper.get("abstract") or ""
    is_dataset = bool(DATASET_TITLE_RE.search(title))
    wants = "code+data" if is_dataset else "code"
    notify = is_dataset and bool(NOTIFY_TOPIC_RE.search(title + " " + abstract))
    return wants, notify


def add(conn, ids, notify=None, wants=None, note=None):
    added = []
    for arxiv_id in ids:
        paper = conn.execute("SELECT * FROM papers WHERE arxiv_id = ?", (arxiv_id,)).fetchone()
        if not paper:
            log(f"{arxiv_id}: not in the papers table, skipped")
            continue
        auto_wants, auto_notify = default_wants_notify(dict(paper))
        w = wants or auto_wants
        n = auto_notify if notify is None else notify
        conn.execute("""
            INSERT INTO release_watch (arxiv_id, added_at, wants, notify, status, note)
            VALUES (?, ?, ?, ?, 'watching', ?)
            ON CONFLICT(arxiv_id) DO UPDATE SET wants = excluded.wants, notify = excluded.notify,
                status = 'watching', note = COALESCE(excluded.note, release_watch.note)
        """, (arxiv_id, date.today().isoformat(), w, int(n), note))
        added.append(arxiv_id)
        log(f"{arxiv_id}: watching (wants {w}{', phone alerts' if n else ''}) — {paper['title'][:70]}")
    conn.commit()
    return added


def notify_phone(row, new_flags, state):
    mentions = ", ".join(state.get("mentions") or []) or "none found"
    what = "; ".join(f"{describe(f)[0]}" for f in sorted(new_flags))[:200]
    url = next((flag_url(f) for f in sorted(new_flags) if flag_url(f)), APP_URL)
    title = f"Dataset release: {(row.get('title') or row['arxiv_id'])[:60]}"
    msg = f"{what}. Page mentions: {mentions}."
    result = subprocess.run([NOTIFY_PHONE, "-t", title, "-g", "package", "-u", url, msg],
                            capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise CheckError(f"notify-phone failed: {result.stderr.strip()[:200]}")
    log(f"  pushed to phone: {title}")


def check(conn, ids=None, today=None, push=True):
    """Check watched papers. Returns (checked, events, errors)."""
    today = today or date.today()
    rows = watched(conn, ids)
    n_events, errors = 0, []
    for row in rows:
        arxiv_id = row["arxiv_id"]
        added = date.fromisoformat(row["added_at"])
        if (today - added).days > WATCH_DAYS:
            conn.execute("UPDATE release_watch SET status = 'expired', note = ? WHERE arxiv_id = ?",
                         (f"Dropped {today}: nothing fully released after {WATCH_DAYS} days", arxiv_id))
            conn.commit()
            log(f"{arxiv_id}: watch expired after {WATCH_DAYS} days")
            continue
        log(f"{arxiv_id}: checking — {(row['title'] or '')[:70]}")
        try:
            state = check_paper(row)
        except (CheckError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
            log(f"{arxiv_id}: CHECK FAILED — {e}")
            errors.append(arxiv_id)
            continue
        old = json.loads(row["state"]) if row["state"] else None
        current = flags(state)
        state["ever"] = sorted(current | set((old or {}).get("ever", [])))
        new = sorted(current - set((old or {}).get("ever", []))) if old else []
        now = datetime.now().isoformat(timespec="seconds")
        for f in new:
            label, detail = describe(f)
            conn.execute("INSERT INTO release_events (arxiv_id, day, detected_at, kind, detail, url) "
                         "VALUES (?, ?, ?, ?, ?, ?)", (arxiv_id, today.isoformat(), now, label, detail, flag_url(f)))
            log(f"  NEW: {label} {detail}")
        n_events += len(new)
        status, note = "watching", row["note"]
        if fully_released(state, row["wants"]):
            status = "released"
            note = (f"Fully released by {today}" if old else f"Already released when first checked ({today})")
            log(f"  fully released — leaving the watch")
        conn.execute("UPDATE release_watch SET state = ?, last_checked = ?, status = ?, note = ? WHERE arxiv_id = ?",
                     (json.dumps(state), now, status, note, arxiv_id))
        conn.commit()
        summary = (f"pages {[p['status'] for p in state['pages'].values()]}, repos "
                   f"{[(n, r['code_files']) for n, r in state['repos'].items()]}, "
                   f"hf {sum(len(v) for v in state['hf'].values())}, coming soon {bool(state['coming_soon'])}")
        log(f"  {summary}")
        data_new = [f for f in new if f.startswith(DATA_PREFIXES) or f == "no_coming_soon"]
        if push and row["notify"] and data_new:
            try:
                notify_phone(row, data_new, state)
            except (CheckError, subprocess.TimeoutExpired) as e:
                log(f"  {e}")
                errors.append(f"{arxiv_id} (notify)")
    return len(rows), n_events, errors


# ---------------------------------------------------------------- cli

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("ids", nargs="+")
    a.add_argument("--notify", action="store_true", default=None, help="push data releases to the phone")
    a.add_argument("--no-notify", dest="notify", action="store_false")
    a.add_argument("--wants", choices=["code", "code+data"])
    a.add_argument("--note")
    d = sub.add_parser("add-date")
    d.add_argument("day")
    r = sub.add_parser("remove")
    r.add_argument("ids", nargs="+")
    ls = sub.add_parser("list")
    ls.add_argument("--all", action="store_true")
    c = sub.add_parser("check")
    c.add_argument("ids", nargs="*")
    c.add_argument("--no-push", action="store_true")
    args = ap.parse_args(argv)

    init_db()
    conn = get_db()
    if args.cmd == "add":
        add(conn, args.ids, notify=args.notify, wants=args.wants, note=args.note)
    elif args.cmd == "add-date":
        ids = [r[0] for r in conn.execute("SELECT arxiv_id FROM papers WHERE date_added = ?", (args.day,))]
        add(conn, ids)
    elif args.cmd == "remove":
        for i in args.ids:
            conn.execute("DELETE FROM release_watch WHERE arxiv_id = ?", (i,))
        conn.commit()
    elif args.cmd == "list":
        for row in watched(conn, include_done=args.all):
            print(f"{row['arxiv_id']}  {row['status']:<9} {row['wants']:<9} {'notify' if row['notify'] else '      '}"
                  f"  {(row['title'] or '')[:60]}  {row['note'] or ''}")
    elif args.cmd == "check":
        log("=" * 20 + " Release watch " + "=" * 20)
        checked, events, errors = check(conn, args.ids or None, push=not args.no_push)
        if errors:
            log(f"Release watch FAILED for {len(errors)}: {', '.join(errors)} ({checked} checked, {events} new)")
            return 1
        log(f"Release watch complete: {checked} checked, {events} new release signal(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
