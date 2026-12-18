"""Read-only message metadata and explicit text representations of mail."""

import re
from datetime import date
from html import escape
from html.parser import HTMLParser
from urllib.parse import quote

from . import mail
from .accounts import Problem
from .mail import Filter, PageSize, Ref, Short


def get_message(ref: Ref) -> dict:
    """Get headers, flags, labels and MIME parts without fetching a body or learning contacts. Part bytes are transfer-encoded octets."""
    from .server import read_message

    return read_message(ref, format="metadata")


def list_messages_by_label(
    account: Short,
    label: Short,
    folder: Short | None = None,
    limit: PageSize = 25,
    before: Ref | None = None,
    include_archive: bool = False,
) -> dict:
    """List metadata and MIME parts by local or IMAP label in a folder or all active folders. Continue with next_before and identical settings."""
    from .server import _search

    page = _search(
        account,
        Filter(label=label),
        folder,
        limit,
        before,
        False,
        include_archive,
        metadata=True,
    )
    return {**page, "count": len(page["messages"])}


def list_messages_in_folder(
    account: Short,
    folder: Short,
    limit: PageSize = 25,
    before: Ref | None = None,
    since: date | None = None,
    until: date | None = None,
) -> dict:
    """List metadata and MIME parts in one allowed folder. IMAP internal dates include since and exclude until. Continue with next_before."""
    from .server import _search

    if since and until and until <= since:
        raise Problem("Дата until должна быть позже since.")
    page = _search(
        account,
        Filter(since=since, before=until),
        folder,
        limit,
        before,
        False,
        False,
        metadata=True,
    )
    return {**page, "count": len(page["messages"])}


def _markdown_text(text):
    # A message's literal text must not create HTML, images or links on its own.
    return re.sub(r"([\\\[\]!*_~|`])", r"\\\1", escape(text, quote=False))


def _safe_link(attrs):
    href = dict(attrs).get("href") or ""
    if not re.fullmatch(
        r"""(?:https?://|mailto:)[^\s\\<>"'\x00-\x1f\x7f]+""", href, re.IGNORECASE
    ):
        return ""
    return quote(href, safe=":/?&=#%+@,;!-.$")


class _BodyRenderer(HTMLParser):
    """Rebuild only inert markup, dropping source attributes and remote embeds."""

    HIDDEN = frozenset(
        {"head", "script", "style", "template", "iframe", "object", "svg"}
    )
    BLOCKS = frozenset(
        {"p", "div", "li", "ul", "ol", "pre", "blockquote", "h1", "h2", "h3"}
    )
    ALLOWED = BLOCKS | {
        "br",
        "a",
        "b",
        "strong",
        "i",
        "em",
        "code",
        "table",
        "thead",
        "tbody",
        "tfoot",
        "tr",
        "td",
        "th",
    }

    def __init__(self, format):
        super().__init__()
        self.format = format
        self.hidden = []
        self.output = []
        self.links = []
        # Count the first row's cells, then mark the separator as emitted.
        self.tables: list[int | None] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.HIDDEN:
            self.hidden.append(tag)
        if self.hidden or tag not in self.ALLOWED:
            return
        if tag == "a":
            href = _safe_link(attrs)
            self.links.append(href)
            if href and self.format == "html":
                self.output.append(f'<a href="{escape(href)}">')
            if href and self.format == "markdown":
                self.output.append("[")
        elif self.format == "html":
            self.output.append(f"<{tag}>")
        elif tag == "table":
            self.tables.append(0)
            self.output.append("\n")
        elif tag == "tr" and self.tables:
            self.output.append("\n|" if self.format == "markdown" else "\n")
        elif tag in {"th", "td"} and self.tables:
            if self.tables[-1] is not None:
                self.tables[-1] += 1
            self.output.append(" ")
        elif tag in self.BLOCKS or tag == "br":
            self.output.append(" " if self.tables else "\n")

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
            return
        if tag not in self.ALLOWED or tag == "br":
            return
        if tag == "a":
            href = self.links.pop() if self.links else ""
            if href and self.format == "html":
                self.output.append("</a>")
            if href and self.format == "markdown":
                self.output.append(f"]({href})")
        elif self.format == "html":
            self.output.append(f"</{tag}>")
        elif tag == "table" and self.tables:
            self.tables.pop()
            self.output.append("\n")
        elif tag == "tr" and self.tables and self.tables[-1] is not None:
            columns = self.tables[-1]
            if columns and self.format == "markdown":
                self.output.append("\n|" + " --- |" * columns)
            self.tables[-1] = None
        elif tag in {"td", "th"} and self.tables:
            self.output.append(" |" if self.format == "markdown" else "\t")
        elif tag in self.BLOCKS:
            self.output.append(" " if self.tables else "\n")

    def handle_data(self, data):
        if self.hidden:
            return
        if self.format == "html":
            self.output.append(escape(data, quote=False))
        else:
            if self.tables and data.isspace() and "\n" in data:
                return
            text = re.sub(r"\s+", " ", data)
            self.output.append(
                _markdown_text(text) if self.format == "markdown" else text
            )


def render_body(content: str, mime: str, format: mail.ReadFormat) -> tuple[str, str]:
    if mime == "text/html":
        parser = _BodyRenderer(format)
        parser.feed(content)
        parser.close()
        content = "".join(parser.output)
        if format != "html":
            content = "\n".join(
                line.strip() for line in content.splitlines() if line.strip()
            )
    elif format == "html":
        content = f"<pre>{escape(content, quote=False)}</pre>"
    elif format == "markdown":
        content = _markdown_text(content)
    return content, "text/plain" if format == "text" else f"text/{format}"
