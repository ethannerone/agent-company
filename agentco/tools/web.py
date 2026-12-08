"""Web search and page fetching. Raw pages never reach a model: we extract text here.

Search: Brave Search API (paid, through the budget gate) or an offline stub.
Fetch:  plain HTTP with robots.txt respected, text extracted with trafilatura.
The stub serves clearly-labelled fixture pages on https://fixtures.agentco.test/ so
build-mode runs work offline; real URLs are always fetched for real.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from functools import cache
from importlib import resources
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from ..config import ResearchCfg

FIXTURE_HOST = "fixtures.agentco.test"
MAX_BYTES = 10_000_000  # raw page size; modern pages exceed 3 MB of HTML. Text kept is capped by fetch_max_chars


class FetchError(RuntimeError):
    pass


class SearchError(RuntimeError):
    pass


@dataclass
class SearchResult:
    title: str
    url: str
    snippet: str


@dataclass
class Page:
    url: str
    final_url: str
    title: str
    text: str


@cache
def _fixtures() -> dict:
    return json.loads(resources.files(__package__).joinpath("fixtures.json").read_text())


# ---- search -----------------------------------------------------------------------

class StubSearch:
    paid = False

    def search(self, query: str, count: int) -> list[SearchResult]:
        return [SearchResult(**r) for r in _fixtures()["search"][:count]]


class BraveSearch:
    paid = True
    URL = "https://api.search.brave.com/res/v1/web/search"

    def __init__(self, api_key: str, client: httpx.Client | None = None):
        self.api_key = api_key
        self.client = client or httpx.Client(timeout=20)

    def search(self, query: str, count: int) -> list[SearchResult]:
        try:
            r = self.client.get(self.URL, params={"q": query, "count": count},
                                headers={"X-Subscription-Token": self.api_key, "Accept": "application/json"})
        except httpx.HTTPError as e:
            raise SearchError(f"Brave unreachable: {e}") from e
        if r.status_code != 200:
            raise SearchError(f"Brave {r.status_code}: {r.text[:300]}")
        results = (r.json().get("web") or {}).get("results") or []
        return [SearchResult(x.get("title", ""), x["url"], x.get("description", "")) for x in results if x.get("url")]


def make_search(cfg: ResearchCfg):
    key = os.environ.get("BRAVE_API_KEY", "")
    if cfg.search == "brave" or (cfg.search == "auto" and key):
        if not key:
            raise SearchError("research.search=brave but BRAVE_API_KEY is not set")
        return BraveSearch(key)
    return StubSearch()


# ---- fetch ------------------------------------------------------------------------

def _extract(html: str, url: str) -> tuple[str, str]:
    import trafilatura

    text = trafilatura.extract(html, url=url, include_comments=False, include_tables=True) or ""
    meta = trafilatura.extract_metadata(html)
    title = (meta.title if meta and meta.title else "") or ""
    return title, text


# Archives, caches and mirrors serve copies of other sites' pages. Fetching through them would get
# around a site that refuses bots (403 or robots.txt), so they are refused outright (owner rule: no ToS games).
PROXY_HOSTS = ("web.archive.org", "archive.org", "archive.ph", "archive.today", "archive.is", "archive.li",
               "archive.md", "webcache.googleusercontent.com", "cachedview.nl", "12ft.io", "r.jina.ai")


def is_proxy(url: str) -> bool:
    host = urlsplit(url).netloc.lower().split(":")[0].removeprefix("www.")
    return any(host == h or host.endswith("." + h) for h in PROXY_HOSTS)


def _pdf_text(data: bytes, max_pages: int = 40) -> tuple[str, str]:
    """Text of a PDF (first `max_pages` pages). Scanned PDFs without a text layer come back empty."""
    import io

    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data))
        pages = [p.extract_text() or "" for p in reader.pages[:max_pages]]
        title = (reader.metadata.title if reader.metadata and reader.metadata.title else "") or ""
    except (PdfReadError, ValueError, KeyError) as e:
        raise FetchError(f"unreadable PDF: {e}") from e
    return str(title), "\n\n".join(pages)


class HttpFetcher:
    def __init__(self, cfg: ResearchCfg, client: httpx.Client | None = None):
        self.cfg = cfg
        self.client = client or httpx.Client(timeout=20, follow_redirects=True,
                                             headers={"User-Agent": cfg.user_agent})
        self._robots: dict[str, RobotFileParser | None] = {}

    def _allowed(self, url: str) -> bool:
        p = urlsplit(url)
        base = f"{p.scheme}://{p.netloc}"
        if base not in self._robots:
            rp = RobotFileParser()
            try:
                r = self.client.get(f"{base}/robots.txt")
                rp.parse(r.text.splitlines() if r.status_code == 200 else [])
            except httpx.HTTPError:
                rp.parse([])
            self._robots[base] = rp
        return self._robots[base].can_fetch(self.cfg.user_agent, url)

    def fetch(self, url: str) -> Page:
        if urlsplit(url).netloc == FIXTURE_HOST:
            return StubFetcher(self.cfg).fetch(url)
        if urlsplit(url).scheme not in ("http", "https"):
            raise FetchError(f"not an http(s) URL: {url}")
        if is_proxy(url):
            raise FetchError(f"archive/cache/mirror copies are not fetched (would bypass the site's own rules): {url}")
        if not self._allowed(url):
            raise FetchError(f"robots.txt disallows fetching {url}")
        # Streamed: the type and size are checked before (and while) reading, so a huge file never lands in memory.
        try:
            with self.client.stream("GET", url) as r:
                if r.status_code != 200:
                    raise FetchError(f"HTTP {r.status_code} for {url}")
                ctype = r.headers.get("content-type", "").lower()
                maybe_pdf = "pdf" in ctype or ctype.startswith("application/octet-stream")
                if "html" not in ctype and "text" not in ctype and not maybe_pdf:
                    raise FetchError(f"unsupported content-type {ctype!r}")
                if int(r.headers.get("content-length") or 0) > MAX_BYTES:
                    raise FetchError("page too large")
                body = bytearray()
                for chunk in r.iter_bytes():
                    body += chunk
                    if len(body) > MAX_BYTES:
                        raise FetchError("page too large")
                final_url, encoding = str(r.url), r.encoding or "utf-8"
        except httpx.HTTPError as e:
            raise FetchError(f"fetch failed: {e}") from e
        content = bytes(body)
        is_pdf = "pdf" in ctype or content[:5] == b"%PDF-"
        if maybe_pdf and not is_pdf:
            raise FetchError(f"unsupported content-type {ctype!r}")
        if is_pdf:
            title, text = _pdf_text(content)
        else:
            html = content.decode(encoding, errors="replace")
            title, text = _extract(html, final_url) if "html" in ctype else ("", html)
        if not text.strip():
            raise FetchError("no readable text on page")
        if not is_pdf and len(text.split()) < 20:
            # Printify's /app pages serve only "Loading..." without JavaScript; on 12-03 eight such pages were
            # summarised by paid workers, and the same one twice.
            raise FetchError(f"page shows almost no text ({text.strip()[:40]!r}); it likely needs JavaScript")
        return Page(url, final_url, title, text[: self.cfg.fetch_max_chars])


class StubFetcher:
    """Serves fixture pages only. Any other URL fails, so tests never hit the network."""

    def __init__(self, cfg: ResearchCfg):
        self.cfg = cfg

    def fetch(self, url: str) -> Page:
        from .sources import norm_url

        pages = {norm_url(u): p for u, p in _fixtures()["pages"].items()}
        p = pages.get(norm_url(url))
        if p is None:
            raise FetchError(f"no fixture page for {url}")
        return Page(url, url, p["title"], p["text"][: self.cfg.fetch_max_chars])
