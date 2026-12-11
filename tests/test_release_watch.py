import json

import pytest

import release_watch as rw


def state(pages=None, repos=None, hf=None, coming_soon=(), text_seen=True):
    return {"pages": pages or {}, "repos": repos or {}, "hf": hf or {"models": [], "datasets": [], "spaces": []},
            "coming_soon": list(coming_soon), "mentions": [], "text_seen": text_seen}


def repo(code=0, weights=0, data=0, releases=(), links=()):
    return {"code_files": code, "weight_files": weights, "data_files": data,
            "releases": [{"tag": t, "assets": []} for t in releases], "links": list(links)}


@pytest.mark.parametrize("url,expected", [
    ("https://ex2333.github.io/scale3d/", "ex2333/scale3d"),
    ("https://someone.github.io/", "someone/someone.github.io"),
    ("https://someone.github.io", "someone/someone.github.io"),
    ("https://example.com/project", None),
])
def test_repo_from_github_io(url, expected):
    assert rw.repo_from_github_io(url) == expected


def test_paper_links_collects_pages_and_repos():
    paper = {"project_url": "https://ex2333.github.io/scale3d/", "code_url": None,
             "abstract": "Code: https://github.com/a/b. Paper https://arxiv.org/abs/1", "comment": None}
    pages, repos = rw.paper_links(paper)
    assert pages == ["https://ex2333.github.io/scale3d/"]
    assert repos == ["a/b", "ex2333/scale3d"]


def test_coming_soon_detection():
    assert rw.COMING_SOON_RE.search("Code (coming soon) Data (coming soon)")
    assert rw.COMING_SOON_RE.search("The dataset will be publicly released after anonymization.")
    assert rw.COMING_SOON_RE.search("- [ ] Release training code")
    assert not rw.COMING_SOON_RE.search("- [x] Release training code")


def test_download_links():
    text = '<a href="https://huggingface.co/datasets/x/y">d</a> https://site.org/scans.zip https://arxiv.org/x.zip'
    assert rw.download_links(text) == {"https://huggingface.co/datasets/x/y", "https://site.org/scans.zip"}


def test_flags_and_full_release_for_dataset():
    waiting = state(pages={"https://p/": {"status": 404, "links": []}},
                    repos={"o/site": repo()}, coming_soon=["coming soon"])
    assert not rw.fully_released(waiting, "code+data")
    code_only = state(repos={"o/r": repo(code=10)})
    assert rw.fully_released(code_only, "code")
    assert not rw.fully_released(code_only, "code+data")
    with_data = state(repos={"o/r": repo(code=10)}, hf={"models": [], "datasets": ["o/d"], "spaces": []})
    assert rw.fully_released(with_data, "code+data")


def test_no_coming_soon_needs_text():
    assert "no_coming_soon" not in rw.flags(state(text_seen=False))
    assert "no_coming_soon" in rw.flags(state(text_seen=True))


@pytest.fixture
def db(tmp_path, monkeypatch):
    import models
    monkeypatch.setattr(models, "DB_PATH", str(tmp_path / "t.db"))
    models.init_db()
    conn = models.get_db()
    conn.execute("INSERT INTO papers (arxiv_id, title, authors, abstract, date_added) VALUES "
                 "('2612.00001', 'SCANS: A Construction Site Dataset', '[]', 'Laser scans with IFC models.', '2026-12-11'),"
                 "('2612.00002', 'Fast Splats', '[]', 'A method.', '2026-12-11')")
    conn.commit()
    return conn


def test_add_sets_wants_and_notify(db):
    rw.add(db, ["2612.00001", "2612.00002"])
    rows = {r["arxiv_id"]: r for r in rw.watched(db)}
    assert (rows["2612.00001"]["wants"], rows["2612.00001"]["notify"]) == ("code+data", 1)
    assert (rows["2612.00002"]["wants"], rows["2612.00002"]["notify"]) == ("code", 0)


def test_check_records_only_new_signals_and_pushes_data(db, monkeypatch):
    from datetime import date
    rw.add(db, ["2612.00001"])
    states = iter([
        state(pages={"https://p/": {"status": 404, "links": []}}, coming_soon=["coming soon"]),
        state(pages={"https://p/": {"status": 200, "links": ["https://p/scans.zip"]}}, coming_soon=["coming soon"]),
        state(pages={"https://p/": {"status": 404, "links": []}}, coming_soon=["coming soon"]),
    ])
    monkeypatch.setattr(rw, "check_paper", lambda row: next(states))
    pushed = []
    monkeypatch.setattr(rw, "notify_phone", lambda row, new, st: pushed.append(new))
    assert rw.check(db, today=date(2026, 12, 11))[1] == 0  # baseline: no events
    assert rw.check(db, today=date(2026, 12, 12))[1] == 2  # page live + download link
    assert pushed == [["download:https://p/scans.zip"]]
    assert rw.check(db, today=date(2026, 12, 13))[1] == 0  # flapping page isn't re-reported
    kinds = [r["kind"] for r in db.execute("SELECT kind FROM release_events")]
    assert sorted(kinds) == ["download link", "project page is live"]


def test_watch_expires(db, monkeypatch):
    from datetime import date
    rw.add(db, ["2612.00002"])
    monkeypatch.setattr(rw, "check_paper", lambda row: pytest.fail("should not check"))
    rw.check(db, today=date.today().replace(year=date.today().year + 1))
    row = rw.watched(db, include_done=True)[0]
    assert row["status"] == "expired" and "90 days" in row["note"]
