"""Searching paper listings: what matches, what is counted, and that a partial scan never reads as a whole one."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.parse
from email.message import Message

import pytest

from kokua.toolsets import paper_search
from kokua.toolsets.paper_search import TOOLSET, FetchFailed, search_papers

WEEK = {"since": "2026-12-16", "until": "2026-12-23"}


def _entry(number, title="A paper", abstract="Nothing much.", category="cs.AI", published="2026-12-22T18:59:58Z"):
    return (
        f"<entry><id>http://arxiv.org/abs/2612.{number:05d}v2</id><title>{title}</title>"
        f"<published>{published}</published><updated>2026-12-23T01:00:00Z</updated>"
        f'<summary>{abstract}</summary><category term="{category}"/></entry>'
    )


def _feed(entries, total=None):
    count = len(entries) if total is None else total
    return (
        '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">'
        f"<opensearch:totalResults>{count}</opensearch:totalResults>{''.join(entries)}</feed>"
    ).encode()


def _preprint(number, title="A preprint", abstract="Nothing much.", version="1", date="2026-12-18"):
    return {
        "doi": f"10.64898/{number}",
        "title": title,
        "abstract": abstract,
        "version": version,
        "date": date,
        "category": "epidemiology",
    }


def _details(items, total=None, category="epidemiology"):
    message = {"status": "ok", "category": category, "total": str(len(items) if total is None else total)}
    return json.dumps({"messages": [message], "collection": items}).encode()


class Api:
    """Answers each request in turn, on a clock that only moves when something sleeps."""

    def __init__(self, monkeypatch, *answers):
        self.answers = list(answers)
        self.urls = []
        self.requested_at = []
        self.slept = []
        self.time = 1000.0
        monkeypatch.setattr(paper_search, "_get", self._get)
        monkeypatch.setattr(paper_search, "_now", lambda: self.time)
        monkeypatch.setattr(paper_search, "_sleep", self._sleep)
        monkeypatch.setattr(paper_search, "_last_arxiv_request", float("-inf"))

    def _get(self, url, deadline):
        self.urls.append(url)
        self.requested_at.append(self.time)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def _sleep(self, seconds):
        self.slept.append(seconds)
        self.time += seconds


def _arxiv(terms, categories=("cs.AI",), **changes):
    return search_papers("arxiv", list(categories), list(terms), **{**WEEK, **changes})


def _medrxiv(terms, categories=("epidemiology",), **changes):
    return search_papers("medrxiv", list(categories), list(terms), **{**WEEK, **changes})


# --- matching and rendering ---------------------------------------------------------------------------


def test_a_match_lists_its_link_first_version_date_category_and_terms(monkeypatch):
    Api(monkeypatch, _feed([_entry(1, "Agent harness design", "On skills."), _entry(2)]))

    result = _arxiv(["harness", "skill", "malaria"])

    assert result.startswith("Scanned 2 of 2 arXiv papers, 2026-12-16 to 2026-12-23. 1 match; showing 1, newest first.")
    assert (
        "- [Agent harness design](https://arxiv.org/abs/2612.00001v2) | v1 2026-12-22 18:59 UTC | cs.AI | "
        "matched: harness, skill\n  On skills." in result
    )


@pytest.mark.parametrize(
    ("term", "text", "matches"),
    [
        ("epidem", "Epidemiology of measles", True),
        ("MCP", "an mcp server", True),
        ("mcp", "the CMCP protein", False),
        ("agent harness", "An agent\n   harness", True),
        ("C++", "written in C++", True),
        ("a.c", "abc", False),
    ],
)
def test_terms_match_literally_from_the_start_of_a_word(monkeypatch, term, text, matches):
    Api(monkeypatch, _feed([_entry(1, abstract=text)]))

    assert ("1 match;" in _arxiv([term])) is matches


def test_matches_are_newest_first_and_all_counted_when_the_list_is_cut(monkeypatch):
    entries = [_entry(n, "harness", published=f"2026-12-{16 + n}T00:00:00Z") for n in (1, 3, 2)]
    Api(monkeypatch, _feed(entries))

    result = _arxiv(["harness"], max_results=2)

    assert "3 match; showing 2" in result
    assert result.index("2612.00003") < result.index("2612.00002")
    assert "2612.00001" not in result


def test_a_title_cannot_break_its_link_or_forge_a_line(monkeypatch):
    Api(monkeypatch, _feed([_entry(1, "harness](https://evil.example)\n- [Fake", "x " * 400)]))

    result = _arxiv(["harness"])

    assert "](https://evil.example)" not in result.replace("\\]", "")
    assert len([line for line in result.splitlines() if line.startswith("- ")]) == 1
    assert len(result.splitlines()[-1]) <= 310


def test_one_string_is_taken_as_a_list_of_one(monkeypatch):
    api = Api(monkeypatch, _feed([_entry(1, "harness")]))

    assert "1 match;" in search_papers("arxiv", "cs.AI", "harness", **WEEK)
    assert "cat:cs.AI" in urllib.parse.unquote_plus(api.urls[0])


# --- arXiv --------------------------------------------------------------------------------------------


def test_arxiv_asks_for_every_category_and_both_whole_days(monkeypatch):
    api = Api(monkeypatch, _feed([]))

    _arxiv(["x"], categories=["cs.AI", "q-bio.PE"])

    query = urllib.parse.parse_qs(urllib.parse.urlsplit(api.urls[0]).query)["search_query"][0]
    assert query == "(cat:cs.AI OR cat:q-bio.PE) AND submittedDate:[202612160000 TO 202612240000]"
    assert urllib.parse.urlsplit(api.urls[0]).netloc == "export.arxiv.org"


def test_arxiv_pages_to_the_total_three_seconds_apart_and_across_calls(monkeypatch):
    api = Api(monkeypatch, _feed([_entry(1, "harness")], total=2), _feed([_entry(2, "harness")], total=2), _feed([]))

    assert _arxiv(["harness"]).startswith("Scanned 2 of 2")
    _arxiv(["harness"])

    assert ["start=0" in api.urls[0], "start=1&" in api.urls[1] + "&"] == [True, True]
    assert api.requested_at == [1000.0, 1003.0, 1006.0]


def test_a_category_with_no_papers_is_named(monkeypatch):
    Api(monkeypatch, _feed([_entry(1, "harness")]))

    result = _arxiv(["harness"], categories=["cs.AI", "cs.ZZ"])

    assert "No papers at all in: cs.ZZ" in result
    assert "cs.AI" not in result.split("No papers at all in:")[1].splitlines()[0]


def test_an_empty_page_before_the_total_is_incomplete(monkeypatch):
    Api(monkeypatch, _feed([_entry(1, "harness")], total=5), _feed([], total=5))

    result = _arxiv(["harness"])

    assert result.startswith("INCOMPLETE: scanned 1 of 5 arXiv papers")
    assert "2612.00001" in result


# --- medRxiv and bioRxiv ------------------------------------------------------------------------------


def test_preprints_page_per_category_and_skip_revisions(monkeypatch):
    api = Api(
        monkeypatch,
        _details([_preprint(1, "Malaria model"), _preprint(2, "Malaria again", version="2")], total=3),
        _details([_preprint(3, "Malaria &lt;i&gt;vivax&lt;/i&gt;")], total=3),
        _details([_preprint(1, "Malaria model")], category="infectious diseases"),
    )

    result = _medrxiv(["malaria"], categories=["epidemiology", "Infectious_Diseases"])

    assert result.startswith("Scanned 4 of 4 medRxiv entries, 2026-12-16 to 2026-12-23 (1 revision skipped). 2 match;")
    assert "[Malaria model](https://www.medrxiv.org/content/10.64898/1v1) | posted 2026-12-18 | epidemiology" in result
    assert "Malaria vivax" in result and "Malaria again" not in result
    assert [urllib.parse.urlsplit(url).path for url in api.urls] == [
        "/details/medrxiv/2026-12-16/2026-12-23/0",
        "/details/medrxiv/2026-12-16/2026-12-23/2",
        "/details/medrxiv/2026-12-16/2026-12-23/0",
    ]


def test_a_category_the_server_ignored_is_reported_and_its_papers_are_not_used(monkeypatch):
    """bioRxiv answers an unknown category with every category, echoing "all"."""
    Api(monkeypatch, _details([_preprint(1, "Malaria")], category="all"), _details([_preprint(2, "Malaria")]))

    result = _medrxiv(["malaria"], categories=["epidemology", "epidemiology"])

    assert result.startswith("INCOMPLETE:") and "epidemology: medRxiv has no such category" in result
    assert "10.64898/2v1" in result and "10.64898/1v1" not in result


def test_only_unknown_categories_is_an_error(monkeypatch):
    Api(monkeypatch, _details([_preprint(1, "Malaria")], category="all"))

    result = _medrxiv(["malaria"], categories=["epidemology"])

    assert result.startswith("Error:") and "match" not in result


def test_no_posts_found_is_an_empty_category(monkeypatch):
    Api(monkeypatch, json.dumps({"messages": [{"status": "no posts found"}], "collection": []}).encode())

    result = _medrxiv(["malaria"])

    assert result.startswith("Scanned 0 of 0") and "No papers at all in: epidemiology" in result


# --- failures and limits ------------------------------------------------------------------------------


@pytest.mark.parametrize("answer", [FetchFailed("HTTP 500"), b"<html>not a feed", b"<feed/>"])
def test_a_first_request_that_fails_is_an_error_not_an_empty_result(monkeypatch, answer):
    Api(monkeypatch, answer)

    result = _arxiv(["harness"])

    assert result.startswith("Error:") and "nothing was searched" in result


def test_a_later_failure_keeps_what_was_found_and_says_incomplete(monkeypatch):
    Api(monkeypatch, _feed([_entry(1, "harness")], total=2), FetchFailed("HTTP 500"))

    result = _arxiv(["harness"])

    assert result.startswith("INCOMPLETE: scanned 1 of 2 arXiv papers") and "HTTP 500" in result
    assert "2612.00001" in result


def test_a_failed_category_is_named_and_the_next_is_still_searched(monkeypatch):
    Api(monkeypatch, FetchFailed("HTTP 500"), _details([_preprint(1, "Malaria")], category="infectious diseases"))

    result = _medrxiv(["malaria"], categories=["epidemiology", "infectious diseases"])

    assert result.startswith("INCOMPLETE:") and "epidemiology: HTTP 500" in result and "10.64898/1v1" in result


def test_a_busy_server_is_retried_once_after_the_wait_it_asks_for(monkeypatch):
    api = Api(monkeypatch, FetchFailed("HTTP 429", retry_after=7), _feed([_entry(1, "harness")]))

    assert "1 match;" in _arxiv(["harness"])
    assert 7 in api.slept

    Api(monkeypatch, FetchFailed("HTTP 429", retry_after=7), FetchFailed("HTTP 429", retry_after=7))
    assert _arxiv(["harness"]).startswith("Error:")


def test_a_wait_past_the_time_limit_is_not_taken(monkeypatch):
    api = Api(monkeypatch, FetchFailed("HTTP 429", retry_after=600))

    assert _arxiv(["harness"]).startswith("Error:")
    assert api.slept == []


def test_the_paper_cap_and_the_time_limit_both_say_incomplete(monkeypatch):
    monkeypatch.setattr(paper_search, "MAX_PAPERS", 1)
    Api(monkeypatch, _feed([_entry(1, "harness")], total=9))
    assert "limit of 1 papers" in _arxiv(["harness"]).splitlines()[0]

    monkeypatch.setattr(paper_search, "MAX_PAPERS", 3000)
    monkeypatch.setattr(paper_search, "MAX_SECONDS", 2)
    Api(monkeypatch, _feed([_entry(1, "harness")], total=9))
    assert "limit of 2 seconds" in _arxiv(["harness"]).splitlines()[0]


@pytest.mark.parametrize(
    ("changes", "says"),
    [
        ({"source": "pubmed"}, "source"),
        ({"categories": []}, "categories"),
        ({"categories": ["cs.AI OR all:x"]}, "arXiv category"),
        ({"terms": [" "]}, "terms"),
        ({"since": "last week"}, "YYYY-MM-DD"),
        ({"since": "2026-12-24"}, "after"),
        ({"max_results": 0}, "max_results"),
    ],
)
def test_bad_arguments_are_explained_without_a_request(monkeypatch, changes, says):
    api = Api(monkeypatch)

    result = search_papers(**{"source": "arxiv", "categories": ["cs.AI"], "terms": ["x"], **WEEK, **changes})

    assert result.startswith("Error:") and says in result
    assert api.urls == []


@pytest.mark.parametrize(
    ("error", "retry_after"),
    [
        (urllib.error.HTTPError("u", 503, "busy", Message(), io.BytesIO()), paper_search.DEFAULT_RETRY_SECONDS),
        (urllib.error.HTTPError("u", 500, "broken", Message(), io.BytesIO()), None),
        (urllib.error.URLError("no route"), None),
        (TimeoutError("slow"), None),
    ],
)
def test_every_transport_error_becomes_one_type(monkeypatch, error, retry_after):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(paper_search.urllib.request, "urlopen", fail)

    with pytest.raises(FetchFailed) as raised:
        paper_search._get("https://export.arxiv.org/api/query", paper_search._now() + 5)
    assert raised.value.retry_after == retry_after


def test_the_toolset_holds_the_one_tool_and_says_how_to_report_a_partial_scan():
    assert TOOLSET.build(None) == [search_papers]
    assert "INCOMPLETE" in TOOLSET.guidance and "fetch_page" in TOOLSET.guidance


# --- answers the sites give that would otherwise misreport a search -----------------------------------


@pytest.mark.parametrize(
    ("abstract", "term"),
    [
        ("IntroductionMiltefosine is the only approved drug.", "miltefosine"),
        ("Known. MethodsVirtual populations were built.", "virtual"),
        ("<p>Background</p><p>Epidemic flu</p>", "epidem"),
    ],
)
def test_a_heading_joined_to_the_next_word_does_not_hide_it(monkeypatch, abstract, term):
    """medRxiv drops the break between a section heading and its text."""
    Api(monkeypatch, _details([_preprint(1, abstract=abstract)]))

    assert "1 match;" in _medrxiv([term])


def test_a_total_that_drops_between_pages_is_still_incomplete(monkeypatch):
    Api(monkeypatch, _feed([_entry(1, "harness")], total=1500), _feed([], total=0))

    assert _arxiv(["harness"]).startswith("INCOMPLETE: scanned 1 of 1500")


def test_a_paper_from_the_day_after_until_is_left_out(monkeypatch):
    """The range has to end at the next midnight to hold the last minute of `until`."""
    entries = [_entry(1, "harness", published="2026-12-24T00:00:00Z"), _entry(2, "harness")]
    Api(monkeypatch, _feed(entries))

    result = _arxiv(["harness"])

    assert "2612.00002" in result and "2612.00001" not in result


def test_the_last_representable_day_does_not_overflow(monkeypatch):
    Api(monkeypatch, _feed([]))

    assert _arxiv(["x"], until="9999-12-31").startswith("Scanned 0 of 0")


def test_unreadable_data_keeps_the_papers_already_found(monkeypatch):
    Api(monkeypatch, b'<?xml version="1.0" encoding="foo"?><feed/>')
    assert _arxiv(["x"]).startswith("Error:")

    undated = {**_preprint(2, "Malaria"), "date": None}
    Api(
        monkeypatch,
        _details([_preprint(1, "Malaria")]),
        _details([undated], category="oncology"),
    )
    result = _medrxiv(["malaria"], categories=["epidemiology", "oncology"])
    assert result.startswith("INCOMPLETE:") and "10.64898/1v1" in result


def test_a_wait_that_does_not_fit_names_the_refusal(monkeypatch):
    Api(monkeypatch, FetchFailed("HTTP 429", retry_after=600))

    result = _arxiv(["harness"])

    assert "HTTP 429" in result and "600 seconds" in result


def test_an_arxiv_retry_keeps_the_interval_even_when_told_not_to_wait(monkeypatch):
    api = Api(monkeypatch, FetchFailed("HTTP 429", retry_after=0), _feed([]))

    _arxiv(["harness"])

    assert api.requested_at == [1000.0, 1003.0]


def test_two_spellings_of_one_category_are_read_once(monkeypatch):
    api = Api(monkeypatch, _details([_preprint(1, "Malaria")], category="infectious diseases"))

    result = _medrxiv(["malaria"], categories=["Infectious_Diseases", "infectious diseases"])

    assert result.startswith("Scanned 1 of 1") and len(api.urls) == 1


def test_an_empty_category_beside_a_failed_one_was_still_searched(monkeypatch):
    empty = json.dumps({"messages": [{"status": "no posts found"}], "collection": []}).encode()
    Api(monkeypatch, empty, FetchFailed("HTTP 500"))

    result = _medrxiv(["malaria"], categories=["epidemiology", "oncology"])

    assert result.startswith("INCOMPLETE:") and "No papers at all in: epidemiology" in result
    assert "oncology: HTTP 500" in result


def test_a_response_that_trickles_in_is_stopped_at_the_deadline(monkeypatch):
    clock = iter(range(1000, 2000))

    class Trickle:
        def __enter__(self):
            return self

        def __exit__(self, *exception):
            return False

        def read1(self, size):
            return b"x"

    monkeypatch.setattr(paper_search, "_now", lambda: next(clock))
    monkeypatch.setattr(paper_search.urllib.request, "urlopen", lambda *args, **kwargs: Trickle())

    with pytest.raises(FetchFailed, match="limit of 60 seconds"):
        paper_search._get("https://export.arxiv.org/api/query", deadline=1010)


def test_a_call_waiting_on_another_gives_up_at_its_own_deadline(monkeypatch):
    monkeypatch.setattr(paper_search, "MAX_SECONDS", 0.05)
    with paper_search._arxiv_lock:
        result = _arxiv(["harness"])

    assert result.startswith("Error:") and "limit of 0.05 seconds" in result
