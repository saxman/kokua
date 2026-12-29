"""Search recent arXiv, medRxiv, and bioRxiv papers by category, date, and term.

Contributes one tool, ``search_papers``, for a job an agent otherwise writes Python for: read a week of
listings and keep what mentions any of several words. That matters most in a scheduled task, where
``execute_python`` is refused because nobody is there to approve it.

It needs no approval because of what its arguments cannot do. The hosts are constants, no argument
becomes a host or a path, and nothing is executed or written. A narrow tool can run unattended where the
general one it replaces cannot.

Terms are matched here and not by the sites, so one rule holds for all three and the scanned count is
true. That count is the other half of the design: a search that stopped early, or that the server
answered with something else, says so in its first line, because "no matches" is otherwise the same
sentence whether the papers were read or not.

The toolset is not named ``papers`` because document collections share the toolset namespace, and that is
a likely name for a folder of papers: taking it would stop such an install from starting.
"""

from __future__ import annotations

import html
import http.client
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from aimu.tools import tool

from kokua.registry import Toolset

ARXIV_URL = "https://export.arxiv.org/api/query"
# Serves both servers. api.medrxiv.org answers the same paths but has been seen to ignore `category`.
PREPRINT_URL = "https://api.biorxiv.org/details"

SOURCE_LABELS = {"arxiv": "arXiv", "medrxiv": "medRxiv", "biorxiv": "bioRxiv"}

MAX_PAPERS = 3000
MAX_SECONDS = 60
REQUEST_TIMEOUT_SECONDS = 30
ARXIV_PAGE_SIZE = 1000
ARXIV_INTERVAL_SECONDS = 3  # arXiv's terms of use for the API
DEFAULT_RETRY_SECONDS = 5
ABSTRACT_CHARS = 300
READ_BYTES = 1 << 16

_ATOM = "{http://www.w3.org/2005/Atom}"
_OPENSEARCH = "{http://a9.com/-/spec/opensearch/1.1/}"
_ARXIV_CATEGORY = re.compile(r"[A-Za-z-]+(\.([A-Za-z-]+|\*))?")

# medRxiv and bioRxiv drop the break after a section heading ("MethodsVirtual populations"), which would hide
# the next word from a match at the start of a word.
_JOINED_HEADING = re.compile(
    r"\b(Abstract|Backgrounds?|Introduction|Importance|Rationale|Aims?|Objectives?|Purpose|Design|Setting|"
    r"Participants|Methods?|Methodology|Findings|Results?|Discussion|Interpretation|Conclusions?|Significance|"
    r"Funding)(?=[A-Z0-9])"
)

_now = time.monotonic
_sleep = time.sleep

# Process-wide, since concurrent tool calls would otherwise each keep their own interval.
_arxiv_lock = threading.Lock()
_last_arxiv_request = float("-inf")


class FetchFailed(Exception):
    """A request gave no usable answer. ``retry_after`` is set when the server said to come back."""

    def __init__(self, message: str, retry_after: Optional[float] = None):
        super().__init__(message)
        self.retry_after = retry_after


@dataclass(frozen=True)
class Paper:
    title: str
    url: str
    published: str  # sorts as text: an ISO date or timestamp
    date_label: str
    categories: tuple[str, ...]
    abstract: str


@dataclass
class Scan:
    """What was read. ``problems`` is empty only when every requested paper was."""

    papers: list[Paper] = field(default_factory=list)
    scanned: int = 0
    total: int = 0
    revisions: int = 0
    empty_categories: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def _out_of_time() -> FetchFailed:
    return FetchFailed(f"it reached the limit of {MAX_SECONDS} seconds")


def _get(url: str, deadline: float) -> bytes:
    remaining = deadline - _now()
    if remaining <= 0:
        raise _out_of_time()
    request = urllib.request.Request(url, headers={"User-Agent": "kokua-papers"})
    try:
        # The timeout covers one socket read, so a slow trickle is stopped by checking between reads.
        with urllib.request.urlopen(request, timeout=min(REQUEST_TIMEOUT_SECONDS, remaining)) as response:
            body = bytearray()
            while chunk := response.read1(READ_BYTES):
                body += chunk
                if _now() >= deadline:
                    raise _out_of_time()
            return bytes(body)
    except urllib.error.HTTPError as error:
        retry_after = None
        if error.code in (429, 503):
            asked = error.headers.get("Retry-After", "")
            retry_after = int(asked) if asked.isdigit() else DEFAULT_RETRY_SECONDS
        raise FetchFailed(f"HTTP {error.code}", retry_after) from error
    except (OSError, http.client.HTTPException) as error:
        raise FetchFailed(str(error) or type(error).__name__) from error


def _wait(seconds: float, deadline: float) -> None:
    if seconds <= 0:
        return
    if _now() + seconds >= deadline:
        raise _out_of_time()
    _sleep(seconds)


def _fetch(url: str, deadline: float, minimum_retry_seconds: float = 0) -> bytes:
    """One response, retried once when the server says it is busy."""
    try:
        return _get(url, deadline)
    except FetchFailed as error:
        if error.retry_after is None:
            raise
        delay = max(error.retry_after, minimum_retry_seconds)
        if _now() + delay >= deadline:
            raise FetchFailed(f"{error}, and the server asked for a wait of {delay} seconds") from error
    _wait(delay, deadline)
    return _get(url, deadline)


def _fetch_arxiv(url: str, deadline: float) -> bytes:
    global _last_arxiv_request
    if not _arxiv_lock.acquire(timeout=max(0, deadline - _now())):
        raise _out_of_time()
    try:
        _wait(_last_arxiv_request + ARXIV_INTERVAL_SECONDS - _now(), deadline)
        try:
            return _fetch(url, deadline, minimum_retry_seconds=ARXIV_INTERVAL_SECONDS)
        finally:
            _last_arxiv_request = _now()
    finally:
        _arxiv_lock.release()


def _clean(text: Optional[str]) -> str:
    """One line of plain text: both sites wrap lines, and bioRxiv escapes inline markup."""
    without_markup = re.sub(r"</?(?:i|b|em|strong|sub|sup|sc)>", "", html.unescape(text or ""), flags=re.IGNORECASE)
    return " ".join(re.sub(r"</?p>", " ", without_markup, flags=re.IGNORECASE).split())


def _parse_arxiv(body: bytes) -> tuple[int, list[Paper]]:
    try:
        feed = ElementTree.fromstring(body)
        total = int(feed.findtext(f"{_OPENSEARCH}totalResults"))
        papers = []
        for entry in feed.iter(f"{_ATOM}entry"):
            published = datetime.fromisoformat(entry.findtext(f"{_ATOM}published"))
            papers.append(
                Paper(
                    title=_clean(entry.findtext(f"{_ATOM}title")),
                    url=entry.findtext(f"{_ATOM}id").strip().replace("http://", "https://", 1),
                    published=published.isoformat(),
                    date_label=f"v1 {published:%Y-%m-%d %H:%M} UTC",
                    categories=tuple(category.get("term", "") for category in entry.iter(f"{_ATOM}category")),
                    abstract=_clean(entry.findtext(f"{_ATOM}summary")),
                )
            )
    except (ElementTree.ParseError, LookupError, TypeError, ValueError, AttributeError) as error:
        raise FetchFailed("the response was not a readable arXiv feed") from error
    return total, papers


def _in_category(paper: Paper, category: str) -> bool:
    if category.endswith(".*"):
        return any(held.lower().startswith(category[:-1].lower()) for held in paper.categories)
    return category.lower() in (held.lower() for held in paper.categories)


def _scan_arxiv(categories: list[str], since: date, until: date, deadline: float) -> Scan:
    scan = Scan()
    any_category = " OR ".join(f"cat:{category}" for category in categories)
    # arXiv reads a bound as that minute's first second, so ending at 2359 would lose the day's last minute.
    end = until + timedelta(days=1) if until < date.max else until
    query = f"({any_category}) AND submittedDate:[{since:%Y%m%d}0000 TO {end:%Y%m%d}0000]"
    while True:
        parameters = {
            "search_query": query,
            "start": scan.scanned,
            "max_results": min(ARXIV_PAGE_SIZE, MAX_PAPERS - scan.scanned),
            "sortBy": "submittedDate",
            "sortOrder": "descending",
        }
        try:
            body = _fetch_arxiv(f"{ARXIV_URL}?{urllib.parse.urlencode(parameters)}", deadline)
            page_total, papers = _parse_arxiv(body)
            scan.total = max(scan.total, page_total)
            if not papers and scan.scanned < scan.total:
                raise FetchFailed("arXiv returned an empty page before the end")
        except FetchFailed as error:
            scan.problems.append(str(error))
            return scan
        scan.papers += [paper for paper in papers if paper.published[:10] <= until.isoformat()]
        scan.scanned += len(papers)
        if scan.scanned >= scan.total:
            scan.empty_categories = [
                category for category in categories if not any(_in_category(paper, category) for paper in scan.papers)
            ]
            return scan
        if scan.scanned >= MAX_PAPERS:
            scan.problems.append(f"it reached the limit of {MAX_PAPERS} papers")
            return scan


def _parse_preprints(body: bytes, source: str, category: str) -> tuple[int, int, list[Paper]]:
    """The total, how many entries this page held, and its first versions."""
    try:
        answer = json.loads(body)
        message = answer["messages"][0]
        if message["status"] == "no posts found":
            return 0, 0, []
        # An unknown category is not refused: the server returns every category and echoes "all".
        if (message["category"] or "").lower() != category:
            raise FetchFailed(f"{SOURCE_LABELS[source]} has no such category, so it was not searched")
        entries = answer["collection"]
        papers = [
            Paper(
                title=_clean(entry["title"]),
                url=f"https://www.{source}.org/content/{urllib.parse.quote(entry['doi'])}v1",
                published=date.fromisoformat(entry["date"]).isoformat(),
                date_label=f"posted {_clean(entry['date'])}",
                categories=(_clean(entry["category"]),),
                abstract=_JOINED_HEADING.sub(r"\1 ", _clean(entry["abstract"])),
            )
            for entry in entries
            if str(entry["version"]) == "1"
        ]
        return int(message["total"]), len(entries), papers
    except (ValueError, LookupError, TypeError, AttributeError) as error:
        raise FetchFailed("the response was not a readable listing") from error


def _scan_preprints(source: str, categories: list[str], since: date, until: date, deadline: float) -> Scan:
    scan = Scan()
    for category in categories:
        read = total = 0
        while True:
            if scan.scanned >= MAX_PAPERS:
                scan.problems.append(f"{category}: it reached the limit of {MAX_PAPERS} papers")
                break
            url = f"{PREPRINT_URL}/{source}/{since}/{until}/{read}?{urllib.parse.urlencode({'category': category})}"
            try:
                page_total, entry_count, papers = _parse_preprints(_fetch(url, deadline), source, category)
                if not entry_count and read < max(total, page_total):
                    raise FetchFailed("the server returned an empty page before the end")
            except FetchFailed as error:
                scan.problems.append(f"{category}: {error}")
                break
            scan.total += max(0, page_total - total)
            total = max(total, page_total)
            read += entry_count
            scan.scanned += entry_count
            scan.revisions += entry_count - len(papers)
            scan.papers += papers
            if read >= total:
                if not total:
                    scan.empty_categories.append(category)
                break
    return scan


def _matcher(term: str) -> re.Pattern:
    return re.compile(r"(?<!\w)" + r"\s+".join(re.escape(word) for word in term.split()), re.IGNORECASE)


def _render(scan: Scan, source: str, terms: list[str], since: date, until: date, max_results: int) -> str:
    matchers = {term: _matcher(term) for term in terms}
    matched = []
    for paper in {paper.url: paper for paper in scan.papers}.values():
        found = [term for term, pattern in matchers.items() if pattern.search(f"{paper.title}\n{paper.abstract}")]
        if found:
            matched.append((paper, found))
    matched.sort(key=lambda match: match[0].published, reverse=True)
    shown = matched[:max_results]

    noun = "papers" if source == "arxiv" else "entries"
    counts = f"{scan.scanned} of {scan.total} {SOURCE_LABELS[source]} {noun}, {since} to {until}"
    if scan.revisions:
        counts += f" ({scan.revisions} revision{'s' if scan.revisions != 1 else ''} skipped)"
    if scan.problems:
        heading = f"INCOMPLETE: scanned {counts}, because {'; '.join(scan.problems)}."
    else:
        heading = f"Scanned {counts}."
    lines = [f"{heading} {len(matched)} match; showing {len(shown)}, newest first."]
    if scan.empty_categories:
        lines.append(f"No papers at all in: {', '.join(scan.empty_categories)} (check the spelling).")
    for paper, found in shown:
        title = paper.title.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
        abstract = paper.abstract
        if len(abstract) > ABSTRACT_CHARS:
            abstract = abstract[:ABSTRACT_CHARS].rstrip() + "..."
        lines.append(
            f"- [{title}]({paper.url}) | {paper.date_label} | {', '.join(paper.categories)} | "
            f"matched: {', '.join(found)}\n  {abstract}"
        )
    return "\n".join(lines)


def _listed(values: list[str]) -> list[str]:
    """Stripped, without blanks or repeats. A model sometimes passes one string for a list of one."""
    values = [values] if isinstance(values, str) else values
    return list(dict.fromkeys(value.strip() for value in values if value.strip()))


@tool
def search_papers(
    source: str, categories: list[str], terms: list[str], since: str, until: str = "", max_results: int = 50
) -> str:
    """List recent papers whose title or abstract mentions any of your terms.

    Reads every paper in the categories and dates you give, then filters. Terms are matched from the start
    of a word, ignoring case, so "epidem" finds "epidemiology". The first line says how many papers were
    scanned; if it starts with INCOMPLETE, some were not, and it says why.

    Args:
        source: "arxiv", "medrxiv", or "biorxiv".
        categories: At least one. arXiv codes such as "cs.AI" or "q-bio.PE"; for medRxiv and bioRxiv, subject
            names such as "epidemiology" or "infectious diseases".
        terms: At least one word or phrase. A paper matches if any of them appears.
        since: First day to include, YYYY-MM-DD. For arXiv, the day version 1 was submitted, in UTC.
        until: Last day to include, YYYY-MM-DD. Leave empty for today.
        max_results: Most papers to list (default 50). Every match is counted either way.
    """
    source = source.strip().lower()
    if source not in SOURCE_LABELS:
        return f"Error: source must be one of {', '.join(SOURCE_LABELS)}, not {source!r}."
    categories, terms = _listed(categories), _listed(terms)
    if not categories:
        return "Error: categories must name at least one category."
    if not terms:
        return "Error: terms must hold at least one word or phrase."
    if source == "arxiv":
        for category in categories:
            if not _ARXIV_CATEGORY.fullmatch(category):
                return f"Error: {category!r} is not an arXiv category code such as cs.AI."
    else:
        categories = _listed([category.replace("_", " ").lower() for category in categories])
    try:
        first = date.fromisoformat(since.strip())
        last = date.fromisoformat(until.strip()) if until.strip() else datetime.now(timezone.utc).date()
    except ValueError:
        return "Error: since and until must be dates written YYYY-MM-DD."
    if first > last:
        return f"Error: since ({first}) is after until ({last})."
    if max_results < 1:
        return "Error: max_results must be 1 or greater."

    deadline = _now() + MAX_SECONDS
    if source == "arxiv":
        scan = _scan_arxiv(categories, first, last, deadline)
    else:
        scan = _scan_preprints(source, categories, first, last, deadline)
    if scan.problems and not scan.scanned and not scan.empty_categories:
        return f"Error: nothing was searched on {SOURCE_LABELS[source]}: {'; '.join(scan.problems)}."
    return _render(scan, source, terms, first, last, max_results)


GUIDANCE = (
    " To survey recent papers by topic and date, call `search_papers`: one call reads a whole listing and keeps "
    "the papers that mention any of your terms. It returns the start of each abstract, so open a paper with "
    "`fetch_page` before saying more about it than that. When its first line starts with INCOMPLETE, report what "
    "was not scanned as a gap in your coverage."
)


TOOLSET = Toolset(
    name="paper_search",
    description="Search recent arXiv, medRxiv, and bioRxiv papers by category, date, and term.",
    build=lambda ctx: [search_papers],
    guidance=GUIDANCE,
)
