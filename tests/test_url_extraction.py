import tempfile
import os

import models

# Point the app at a throwaway DB before import triggers init_db().
models.DB_PATH = os.path.join(tempfile.mkdtemp(), "test.db")

from arxiv_app import extract_code_urls_filter


def test_code_url_from_abstract():
    paper = {"abstract": "Code at https://github.com/foo/bar.", "comment": None}
    assert extract_code_urls_filter(paper) == [("code", "https://github.com/foo/bar")]


def test_trailing_punctuation_stripped():
    paper = {"abstract": "See https://github.com/foo/bar), thanks.", "comment": None}
    assert extract_code_urls_filter(paper) == [("code", "https://github.com/foo/bar")]


def test_project_url_needs_project_keyword():
    with_kw = {"abstract": None, "comment": "Project page: https://foo.github.io/bar"}
    without_kw = {"abstract": None, "comment": "See https://foo.github.io/bar"}
    assert ("project", "https://foo.github.io/bar") in extract_code_urls_filter(with_kw)
    assert extract_code_urls_filter(without_kw) == []


def test_arxiv_urls_excluded_from_project_links():
    paper = {"abstract": None, "comment": "Project page https://arxiv.org/abs/1234.5678"}
    assert extract_code_urls_filter(paper) == []


def test_db_fields_take_priority_and_dedupe():
    paper = {
        "code_url": "https://github.com/foo/bar",
        "project_url": "https://foo.github.io/",
        "abstract": "Code: https://github.com/foo/bar",
        "comment": None,
    }
    urls = extract_code_urls_filter(paper)
    assert urls == [
        ("project", "https://foo.github.io/"),
        ("code", "https://github.com/foo/bar"),
    ]


FRONT_MATTER_HTML = """<html><body><nav><a href="https://info.arxiv.org/help">Help</a></nav>
<article class="ltx_document">
<h1 class="ltx_title">Some Method</h1>
<span class="ltx_contact ltx_role_email"><a href="mailto:a@example.comhttps://someone.github.io/SomeMethod/">a@example.comhttps://someone.github.io/SomeMethod/</a></span>
<div class="ltx_abstract">We release code at <a href="https://github.com/someone/somemethod">https://github.com/someone/somemethod</a>.</div>
<section id="S1">Built on <a href="https://github.com/other/baseline">baseline</a>.</section>
<section id="bib" class="ltx_bibliography"><a href="https://doi.org/10.1/x">x</a></section>
</article>
<footer><a href="https://github.com/arXiv/html_feedback/issues">feedback</a></footer></body></html>"""


def test_front_matter_urls_finds_mangled_email_link_and_skips_body():
    from fetch_thumbnails import front_matter_urls, classify_urls
    urls = front_matter_urls(FRONT_MATTER_HTML)
    assert urls == ["https://someone.github.io/SomeMethod/", "https://github.com/someone/somemethod"]
    project, code = classify_urls(" ".join(urls))
    assert project == ["https://someone.github.io/SomeMethod/"]
    assert code == ["https://github.com/someone/somemethod"]
