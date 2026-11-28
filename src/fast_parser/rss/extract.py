from __future__ import annotations

from typing import Protocol


class TextExtractor(Protocol):
    def extract(self, html: str, url: str) -> str | None:
        """Return plain article text, or None when nothing usable was found."""


class PageExtractor:
    """Article text from the page. A tagged article body is read without trafilatura.

    Trafilatura stays for pages where the fast reader finds only a short fragment.
    """

    def extract(self, html: str, url: str) -> str | None:
        quick = _article_text(html)
        if quick and len(quick) >= 500:
            return quick
        slow = TrafilaturaExtractor().extract(html, url)
        if slow and len(slow) >= len(quick or ""):
            return slow
        return quick or slow


def _article_text(html: str) -> str | None:
    try:
        from selectolax.parser import HTMLParser
    except ImportError:
        return None
    tree = HTMLParser(html)
    for node in tree.css("script, style, noscript, nav, footer, header, form"):
        node.decompose()
    article = (
        tree.css_first("article")
        or tree.css_first('[itemprop="articleBody"]')
        or tree.css_first("main")
    )
    if article is None:
        return None
    from fast_parser.textutil import normalize_ws

    text = normalize_ws(article.text(separator=" ") or "")
    return text or None


class TrafilaturaExtractor:
    """Lazy wrapper so tests and `--help` do not pay the import unless needed."""

    def extract(self, html: str, url: str) -> str | None:
        import warnings

        # trafilatura pulls urllib3, which warns once if PySocks is absent.
        warnings.filterwarnings(
            "ignore",
            message="SOCKS support in urllib3 requires the installation of optional dependencies",
        )
        import trafilatura

        text = trafilatura.extract(
            html,
            url=url,
            include_comments=False,
            include_tables=False,
            favor_precision=True,
        )
        if text is None:
            return None
        cleaned = text.strip()
        return cleaned or None
