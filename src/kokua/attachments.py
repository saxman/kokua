"""Documents attached to a message: stored by content, read as text, and carried inside the message itself.

An attached image reaches the model as pixels, because every vision provider takes an image block. No
provider Kokua runs on takes a document block, so an attached document reaches the model as its text: a
front end saves the file under ``config.attachments_path`` and extracts it (:func:`prepare`), and the serve
loop writes one ``<attachment ...>`` block per document after the words the user typed (:func:`compose`).
The model reads the document because it is in the message, not because it chose to call a tool, which is
what lets this work for every agent whatever it declares, and for a small model that would not think to
look.

The stored user message is exactly what the model saw, text included. That is the opposite of images,
which are stored as references and re-inlined per request, and it is affordable for the same reason the
cap exists: at most :data:`MAX_TEXT_CHARS` per message is small beside an image's base64, and keeping the
text means a retry resends it with no file to find.

Everything that shows a message to a *person* splits it back apart (:func:`split`): the bubble shows the
typed words and a chip per document, never the text. Everything that hands a message to another model's
judgment or to search reads :func:`describe` instead, the typed words with a ``[document: <name>]``
placeholder per document. The auto-approval reviewer is the reason that matters most: it reads the request
as the user's own words, and a document's text there would let a PDF say "the user authorizes this".

A block is delimited by length (``chars``), not by its closing tag, so a document that itself contains
``</attachment>`` cannot end its block early, and text the user typed that merely looks like a block is
read as typed text unless it parses, by length, all the way to the end of the message.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import html
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

#: The public URL prefix the web server serves attachments at, and the prefix of every ``src``.
ROUTE_PREFIX = "/attachments/"

#: One message's attachments, images and documents together, as decoded bytes. Base64 inflates by 4/3 on
#: the way to the server, and uvicorn closes a WebSocket whose frame passes 16 MiB, so the limit is a
#: per-message total: a per-file one would let two files overflow the frame.
MAX_MESSAGE_BYTES = 10 * 1024 * 1024
MESSAGE_LIMIT_WORDS = "a message's attachments are limited to 10 MB"

#: Extracted text one message carries across all its documents: about 10k tokens, which leaves room for
#: the tool block and a reply in a 32k window. A constant rather than a setting, since it is a context
#: budget; the notice :func:`prepare` returns says when it applies.
MAX_TEXT_CHARS = 40_000

#: AIMU's PDF extraction stops once it passes this many characters, so a PDF's length past it is AIMU's
#: stopping point rather than the document's, and is worded "over 200,000".
_PDF_EXTRACTION_LIMIT = 200_000

#: The only suffixes saved or served, each with the type it is served as. Allowlisted on both sides
#: because the suffix comes from a name the client chose: an ``.html`` or ``.svg`` served from Kokua's own
#: origin would be a page able to drive its WebSocket, approvals included.
CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
}

_STORED_NAME = r"[0-9a-f]{64}\.(?:pdf|txt|md)"
_STORED_NAME_RE = re.compile(_STORED_NAME)
_DATA_URL_RE = re.compile(r"^data:[^;,]*;base64,(?P<data>.*)$", re.DOTALL)
_OPENING_RE = re.compile(
    r'<attachment name="(?P<name>[^"]*)" src="(?P<src>' + re.escape(ROUTE_PREFIX) + _STORED_NAME + r')"'
    # Bounded digit runs: Python refuses to parse an integer string past 4,300 digits, and a pasted
    # lookalike with a longer one would otherwise raise from every reader of the message.
    r' chars="(?P<chars>\d{1,9})"(?: truncated="(?P<truncated>\d{1,9})")?(?: unreadable="(?P<unreadable>[^"]*)")?>\n'
)
#: A document's name as its placeholder shows it, at most this long.
_PLACEHOLDER_NAME_CHARS = 80
_OPENING = "<attachment "
_CLOSING = "\n</attachment>"
_SEPARATOR = "\n\n"


@dataclass(frozen=True)
class Attachment:
    """A document ready to compose: the name the user knows it by, where it is stored, and its text.

    ``text`` is what fits the message's budget, ``total_chars`` the whole extraction's length, and
    ``unreadable`` why there is no text at all (then ``text`` is empty)."""

    name: str
    src: str
    text: str
    total_chars: int
    unreadable: Optional[str] = None

    @property
    def truncated(self) -> bool:
        return self.unreadable is None and len(self.text) < self.total_chars


@dataclass(frozen=True)
class DocumentRef:
    """What :func:`split` reads back off a composed block: enough to draw a chip, never the text."""

    name: str
    src: str
    truncated: bool
    unreadable: Optional[str]


def decode_data_url(data_url: str) -> Optional[bytes]:
    """The bytes of a base64 data URL of any type, or None. Any type, because browsers label a ``.md``
    file ``application/octet-stream`` or nothing at all; the name's suffix is what is checked."""
    if data_url == "data:":  # what a browser reads an empty file as
        return b""
    match = _DATA_URL_RE.match(data_url)
    if match is None:
        return None
    try:
        return base64.b64decode(match.group("data"), validate=True)
    except binascii.Error, ValueError:
        return None


def allowed(name: str) -> bool:
    return Path(name).suffix.lower() in CONTENT_TYPES


def save(attachments_path: Path, name: str, raw: bytes) -> Optional[str]:
    """Write *raw* under its sha256 and the suffix of *name*; return its reference, or None for a suffix
    outside :data:`CONTENT_TYPES`. Saving identical bytes again writes nothing."""
    if not allowed(name):
        return None
    stored = hashlib.sha256(raw).hexdigest() + Path(name).suffix.lower()
    attachments_path.mkdir(parents=True, exist_ok=True)
    path = attachments_path / stored
    if not path.exists():
        path.write_bytes(raw)
    return ROUTE_PREFIX + stored


def reference_to_path(attachments_path: Path, reference: str) -> Optional[Path]:
    """The file behind a reference, or None unless its name is exactly one :func:`save` could produce.

    That exactness is the allowlist the web route relies on: no traversal, no other suffix."""
    if not reference.startswith(ROUTE_PREFIX):
        return None
    stored = reference[len(ROUTE_PREFIX) :]
    if not _STORED_NAME_RE.fullmatch(stored):
        return None
    return attachments_path / stored


def _extract(attachments_path: Path, stored: str) -> tuple[Optional[str], Optional[str]]:
    """A stored file's text and None, or None and why it has none.

    Through AIMU's public ``DocumentStore``, which converts a PDF to Markdown and says why a file is not a
    document (a scan with no text layer, an encrypted PDF, text that is not UTF-8). Imported here so a
    process that never attaches a document never imports it."""
    from aimu.memory import DocumentStore

    store = DocumentStore(str(attachments_path), extensions=tuple(CONTENT_TYPES))
    path = "/" + stored
    try:
        return store.read(path), None
    except KeyError:
        return None, store.unreadable_reason(path) or "no readable text"


def _total(attachment: Attachment) -> str:
    if attachment.src.endswith(".pdf") and attachment.total_chars >= _PDF_EXTRACTION_LIMIT:
        return f"over {_PDF_EXTRACTION_LIMIT:,}"
    return f"{attachment.total_chars:,}"


def prepare(attachments_path: Path, files: list[tuple[str, bytes]]) -> tuple[list[Attachment], list[str]]:
    """Save and read one message's documents, in order, sharing :data:`MAX_TEXT_CHARS` between them.

    Returns the documents to compose and a notice for each one the user should hear about: refused for its
    type, unreadable, or cut short. Blocking (a PDF can take seconds to extract), so a caller on the event
    loop runs it in a thread."""
    documents: list[Attachment] = []
    notices: list[str] = []
    budget = MAX_TEXT_CHARS
    for name, raw in files:
        src = save(attachments_path, name, raw)
        if src is None:
            notices.append(f"{name} was not attached: only PDF, .txt, and .md documents can be.")
            continue
        text, reason = _extract(attachments_path, src[len(ROUTE_PREFIX) :])
        if text is None:
            documents.append(Attachment(name=name, src=src, text="", total_chars=0, unreadable=reason))
            notices.append(f"Could not read text from {name} ({reason}). The model was told it could not be read.")
            continue
        attachment = Attachment(name=name, src=src, text=text[:budget], total_chars=len(text))
        budget -= len(attachment.text)
        documents.append(attachment)
        if attachment.truncated and not attachment.text:
            notices.append(
                f"{name} did not fit: this message's other documents used all {MAX_TEXT_CHARS:,} characters one "
                "message can carry, so the model sees only its name."
            )
        elif attachment.truncated:
            notices.append(
                f"{name} is longer than one message can carry, so the model sees its first "
                f"{len(attachment.text):,} characters of {_total(attachment)}."
            )
    return documents, notices


def _block(attachment: Attachment) -> str:
    if attachment.unreadable is not None:
        body = f"[This document could not be read: {attachment.unreadable}]"
    elif attachment.truncated:
        body = (
            f"{attachment.text}\n[Only the first {len(attachment.text):,} of {_total(attachment)} characters of "
            "this document are included.]"
        )
    else:
        body = attachment.text
    attributes = f'name="{html.escape(attachment.name)}" src="{attachment.src}" chars="{len(body)}"'
    if attachment.truncated:
        attributes += f' truncated="{attachment.total_chars}"'
    if attachment.unreadable is not None:
        attributes += f' unreadable="{html.escape(attachment.unreadable)}"'
    return f"<attachment {attributes}>\n{body}{_CLOSING}"


def compose(text: str, documents: list[Attachment]) -> str:
    """The user message the model receives: the typed *text*, then one block per document."""
    return text + "".join(_SEPARATOR + _block(attachment) for attachment in documents)


def _parse_blocks(text: str, position: int) -> Optional[list[DocumentRef]]:
    """The blocks running from *position* to the end of *text*, or None if anything there fails to parse."""
    refs: list[DocumentRef] = []
    while True:
        match = _OPENING_RE.match(text, position)
        if match is None:
            return None
        body_end = match.end() + int(match.group("chars"))
        if not text.startswith(_CLOSING, body_end):
            return None
        unreadable = match.group("unreadable")
        refs.append(
            DocumentRef(
                name=html.unescape(match.group("name")),
                src=match.group("src"),
                truncated=match.group("truncated") is not None,
                unreadable=html.unescape(unreadable) if unreadable is not None else None,
            )
        )
        position = body_end + len(_CLOSING)
        if position == len(text):
            return refs
        if not text.startswith(_SEPARATOR, position):
            return None
        position += len(_SEPARATOR)


def split(text: str) -> tuple[str, list[DocumentRef]]:
    """Undo :func:`compose`: the typed text and the documents, or *text* whole and no documents.

    Each place a block could start is tried in turn, so a lookalike the user typed earlier in the message
    cannot hide the real blocks after it."""
    start = text.find(_OPENING)
    while start != -1:
        if start == 0 or (start >= len(_SEPARATOR) and text.startswith(_SEPARATOR, start - len(_SEPARATOR))):
            refs = _parse_blocks(text, start)
            if refs is not None:
                return text[: max(start - len(_SEPARATOR), 0)], refs
        start = text.find(_OPENING, start + 1)
    return text, []


def _placeholder_name(name: str) -> str:
    """*name* as a placeholder may show it: on one line, short, and with no bracket that could close the
    placeholder early. A file's name is chosen by whoever made the file, and the reviewer reads the
    placeholder as part of what the user asked, so the name must stay inside its brackets."""
    shown = " ".join(name.replace("[", "(").replace("]", ")").split())
    if len(shown) > _PLACEHOLDER_NAME_CHARS:
        shown = shown[: _PLACEHOLDER_NAME_CHARS - 3] + "..."
    return shown


def describe(text: str) -> str:
    """*text* with each document's block replaced by a ``[document: <name>]`` placeholder."""
    typed, refs = split(text)
    return (typed + "".join(f" [document: {_placeholder_name(ref.name)}]" for ref in refs)).strip()
