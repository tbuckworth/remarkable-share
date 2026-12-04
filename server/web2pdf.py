#!/usr/bin/env python3
"""Convert a web article to a clean, tight-margin PDF for reMarkable."""

from __future__ import annotations

import argparse
import html
import ipaddress
import json
import re
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urljoin, urlparse, parse_qs

import requests
from bs4 import BeautifulSoup
from readability import Document

import platform
if platform.system() == "Darwin":
    CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
else:
    CHROME = "google-chrome"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
}

# Clean CSS optimized for reMarkable (tight margins, full-width, readable)
CLEAN_CSS = """
@page {
    size: A4;
    margin: 0;  /* zero page margin = no room for Chrome header/footer */
}
body {
    font-family: Georgia, 'Times New Roman', serif;
    font-size: 14pt;
    line-height: 1.5;
    color: #000;
    max-width: 100%;
    margin: 0;
    padding: 1.5cm 1.2cm;  /* visual margins via padding instead */
}
h1 { font-size: 18pt; margin: 0 0 0.5em 0; line-height: 1.2; }
h2 { font-size: 14pt; margin: 1.2em 0 0.4em 0; }
h3 { font-size: 12pt; margin: 1em 0 0.3em 0; }
p { margin: 0.5em 0; text-align: justify; }
img { max-width: 100%; height: auto; margin: 0.5em 0; }
figure { margin: 0.5em 0; }
figcaption { font-size: 9pt; color: #444; font-style: italic; }
blockquote {
    border-left: 2pt solid #666;
    margin: 0.5em 0 0.5em 0;
    padding: 0.2em 0 0.2em 0.8em;
    font-style: italic;
}
pre, code {
    font-family: 'Courier New', monospace;
    font-size: 9pt;
    background: #f5f5f5;
    padding: 0.1em 0.3em;
}
pre { padding: 0.5em; overflow-x: auto; white-space: pre-wrap; }
table { border-collapse: collapse; width: 100%; margin: 0.5em 0; }
th, td { border: 1px solid #ccc; padding: 0.3em 0.5em; font-size: 10pt; }
th { background: #f0f0f0; font-weight: bold; }
a { color: #000; text-decoration: underline; }
ul, ol { margin: 0.5em 0; padding-left: 1.5em; }
li { margin: 0.2em 0; }
.title-block { margin-bottom: 1em; border-bottom: 1px solid #ccc; padding-bottom: 0.5em; }
.title-block .meta { font-size: 9pt; color: #666; margin-top: 0.3em; }
.title-block .date { font-size: 12pt; font-weight: bold; margin: 0.2em 0 0.3em 0; }
.title-block .dropped { font-size: 11pt; margin-top: 0.4em; padding: 0.3em 0.5em; border: 1pt solid #000; }
"""

KATEX_HEAD = (
    '<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/katex@0.16.27/dist/katex.min.css">\n'
    '<script defer src="https://cdn.jsdelivr.net/npm/katex@0.16.27/dist/katex.min.js"></script>\n'
    '<script defer src="https://cdn.jsdelivr.net/npm/katex@0.16.27/dist/contrib/auto-render.min.js"'
    ' onload="renderMathInElement(document.body,{delimiters:['
    '{left:\'$$\',right:\'$$\',display:true},'
    '{left:\'$\',right:\'$\',display:false}]});"></script>'
)


# --- SSRF guard ---------------------------------------------------------------
# Only relevant when something fetches a URL *chosen by someone else* — i.e. the
# server. Run from the CLI on your own machine, fetching localhost is a feature,
# so the guard is opt-in via guard=True rather than always on.


class BlockedURLError(ValueError):
    """A URL the server must not fetch on a caller's behalf."""


def assert_fetchable(url: str) -> None:
    """Reject non-HTTP schemes and hosts resolving off the public internet.

    Without this, anyone who can reach /convert can use the server as a proxy
    into the network it sits on — routers, printers, admin panels, metadata
    endpoints.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise BlockedURLError(f"scheme {parsed.scheme or '(none)'!r} is not allowed")
    if not parsed.hostname:
        raise BlockedURLError("URL has no host")

    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
    except socket.gaierror as exc:
        raise BlockedURLError(f"cannot resolve {parsed.hostname!r}") from exc

    # Check *every* A/AAAA record: a host that resolves to one public and one
    # private address must still be refused.
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            raise BlockedURLError(
                f"{parsed.hostname} resolves to non-public address {ip}"
            )


def guarded_request(method: str, url: str, *, max_redirects: int = 5, **kwargs):
    """requests.request, following redirects manually so each hop is validated.

    requests' own redirect handling would check only the URL we started with,
    leaving a public URL free to 302 into private space.
    """
    kwargs["allow_redirects"] = False
    for _ in range(max_redirects + 1):
        assert_fetchable(url)
        resp = requests.request(method, url, **kwargs)
        if resp.is_redirect or resp.is_permanent_redirect:
            location = resp.headers.get("Location")
            if not location:
                return resp
            url = urljoin(url, location)
            continue
        return resp
    raise BlockedURLError(f"more than {max_redirects} redirects")


def fetch_page(url: str, guard: bool = False) -> str:
    if guard:
        resp = guarded_request("GET", url, headers=HEADERS, timeout=30)
    else:
        resp = requests.get(url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    return resp.text


# --- Google Docs support ------------------------------------------------------
# A plain GET of a docs.google.com/.../edit URL returns only a JavaScript loader
# shell, so Readability salvages nothing but "JavaScript isn't enabled...". Google
# Docs instead expose a native, fully-structured HTML export that we use directly.
GDOC_RE = re.compile(
    r"docs\.google\.com/document/(?:u/\d+/)?d/(?!e/)([A-Za-z0-9_-]+)"
)


def google_doc_id(url: str) -> str | None:
    """Return the document id if this is a standard Google Docs URL, else None."""
    m = GDOC_RE.search(url or "")
    return m.group(1) if m else None


def fetch_google_doc(doc_id: str) -> str:
    """Fetch a Google Doc's native HTML export (requires link-share or auth)."""
    url = f"https://docs.google.com/document/d/{doc_id}/export?format=html"
    resp = requests.get(url, headers=HEADERS, timeout=30, allow_redirects=True)
    if "accounts.google.com" in resp.url or "ServiceLogin" in resp.text[:5000]:
        raise PermissionError(
            "Google Doc isn't accessible without signing in. Enable "
            "'Anyone with the link can view' on the doc, then re-share it."
        )
    resp.raise_for_status()
    return resp.text


def extract_google_doc(export_html: str) -> tuple[str, str]:
    """Extract (title, body HTML) from a Google Docs HTML export.

    Google encodes bold/italic/underline as CSS classes in a <style> block, so we
    resolve those classes into semantic inline styles before stripping Google's
    classes — otherwise stripping would drop all character formatting. Typography
    (font, size, margins) is then governed by our reMarkable CLEAN_CSS.
    """
    soup = BeautifulSoup(export_html, "html.parser")

    # Map Google's formatting classes (.c3{font-weight:700}, etc.) to semantics.
    css = "".join(s.string or "" for s in soup.find_all("style"))
    bold, italic, underline = set(), set(), set()
    for cls, decls in re.findall(r"\.([A-Za-z0-9_-]+)\s*\{([^}]*)\}", css):
        if re.search(r"font-weight\s*:\s*(?:bold|[6-9]00)", decls, re.I):
            bold.add(cls)
        if re.search(r"font-style\s*:\s*italic", decls, re.I):
            italic.add(cls)
        if re.search(r"text-decoration\s*:\s*underline", decls, re.I):
            underline.add(cls)

    body = soup.body or soup

    # Title: the Google "Title" paragraph style, else first heading, else <title>.
    title_el = body.find(class_="title") or body.find(["h1", "h2"])
    title = (
        title_el.get_text(strip=True) if title_el and title_el.get_text(strip=True)
        else (soup.title.string.strip() if soup.title and soup.title.string else None)
    ) or "Google Doc"
    # Drop it from the body so clean_html's title block doesn't duplicate it.
    if title_el and title_el.get_text(strip=True) == title:
        title_el.decompose()

    # Resolve formatting classes -> inline styles, then strip Google's attributes.
    for el in body.find_all(True):
        classes = el.get("class") or []
        styles = []
        if any(c in bold for c in classes):
            styles.append("font-weight:bold")
        if any(c in italic for c in classes):
            styles.append("font-style:italic")
        if any(c in underline for c in classes):
            styles.append("text-decoration:underline")
        if styles:
            el["style"] = ";".join(styles)
        else:
            el.attrs.pop("style", None)
        el.attrs.pop("class", None)
        el.attrs.pop("id", None)

    # Unwrap Google's redirect links: google.com/url?q=<real>&... -> <real>.
    for a in body.find_all("a"):
        href = a.get("href", "")
        if "google.com/url" in href:
            q = parse_qs(urlparse(href).query).get("q")
            if q:
                a["href"] = q[0]

    return title, body.decode_contents()


def preserve_math(html: str) -> str:
    """Replace CKEditor/KaTeX math elements with $-delimited LaTeX before Readability."""
    soup = BeautifulSoup(html, "html.parser")
    changed = False
    for el in soup.find_all(class_="ck-math-tex"):
        tex = el.get("data-math-tex")
        if not tex:
            continue
        display = "ck-math-tex-display" in (el.get("class") or [])
        delim = "$$" if display else "$"
        el.replace_with(delim + tex + delim)
        changed = True
    return str(soup) if changed else html


# --- Figures, headings and the publication date (Dec 2026) -----------------------
# Readability (here readability-lxml) deletes elements whose class matches words like
# "header" before it scores the page. Tailwind sites put scroll-mt-[...--header-h...]
# on every figure and heading, so openai.com lost all of them; other heuristics drop
# figures elsewhere (anthropic.com, Medium). So: trim utility classes on content tags
# before extraction, put back lost <figure>s afterwards, say on page 1 what is still
# missing, and always print the publication date (never the send date).
# Mirrors chrome-extension/src/article.js; keep the two in step.

CONTENT_TAGS = ["figure", "picture", "img", "figcaption", "h1", "h2", "h3", "h4", "h5", "h6"]
UTILITY_TOKEN = re.compile(r"[\[\]():@/]")


def protect_content(html: str, url: str = "") -> str:
    """Drop utility-class tokens (values or variants: [ ] ( ) : @ /) from content tags,
    and caption links to the image file itself ("View source image"): Readability counts
    their text as link density and drops short captions for it."""
    soup = BeautifulSoup(html, "html.parser")
    changed = False
    for a in soup.select("figcaption a[href]"):
        if not IMAGE_FILE.search(urlparse(urljoin(url, a["href"])).path):
            continue
        parent = a.parent
        a.decompose()
        if parent is not None and parent.name != "figcaption" and not parent.get_text(strip=True) \
                and not parent.find("img"):
            parent.decompose()
        changed = True
    for el in soup.find_all(CONTENT_TAGS):
        classes = el.get("class") or []
        keep = [c for c in classes if not UTILITY_TOKEN.search(c)]
        if len(keep) != len(classes):
            changed = True
            if keep:
                el["class"] = keep
            else:
                del el["class"]
    return str(soup) if changed else html


MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_MONTH = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_DAY = r"(\d{1,2})(?:st|nd|rd|th)?"
TEXT_DATE_RE = re.compile(
    rf"\b(?:{_MONTH}\s+{_DAY},?\s+(\d{{4}})|{_DAY}\s+{_MONTH},?\s+(\d{{4}}))(?!\d)", re.I
)
ISO_DATE_RE = re.compile(r"\b(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?!\d)")
DATE_META = [
    "article:published_time", "og:article:published_time", "og:published_time", "datepublished",
    "citation_publication_date", "citation_online_date", "citation_date", "dc.date.issued",
    "dcterms.issued", "dc.date", "dcterms.date", "parsely-pub-date", "sailthru.date", "pubdate",
    "publish-date", "publish_date", "date",
]


def _valid_date(y, m, d) -> str | None:
    y, m, d = int(y), int(m), int(d)
    if 1900 <= y <= 2100 and 1 <= m <= 12 and 1 <= d <= 31:
        return f"{y:04d}-{m:02d}-{d:02d}"
    return None


def to_iso_date(value) -> str | None:
    """The first date in value as YYYY-MM-DD: ISO forms and written-out English forms."""
    if not value:
        return None
    s = str(value)
    iso = ISO_DATE_RE.search(s)
    if iso:
        return _valid_date(*iso.groups())
    t = TEXT_DATE_RE.search(s)
    if not t:
        return None
    mon, day, year = (t.group(1), t.group(2), t.group(3)) if t.group(1) else (t.group(5), t.group(4), t.group(6))
    return _valid_date(year, MONTHS.index(mon.lower()[:3]) + 1, day)


def format_date(iso: str) -> str:
    """2025-12-18 -> 18 Dec 2025, and a month alone, 2026-08 -> Aug 2026, without the locale."""
    m = re.fullmatch(r"(\d{4})-(\d{2})(?:-(\d{2}))?", iso or "")
    if not m or not 1 <= int(m.group(2)) <= 12:
        return ""
    month = f"{MONTHS[int(m.group(2)) - 1].title()} {m.group(1)}"
    return f"{int(m.group(3))} {month}" if m.group(3) else month


MONTH_YEAR_RE = re.compile(rf"\b{_MONTH}\s+((?:19|20)\d{{2}})(?!\d)", re.I)


def to_iso_month(value) -> str | None:
    """A month and year with no day ("August 2026"), as YYYY-MM."""
    m = MONTH_YEAR_RE.search(str(value or ""))
    return m and f"{m.group(2)}-{MONTHS.index(m.group(1).lower()[:3]) + 1:02d}"


def _json_ld_dates(soup):
    def walk(node):
        if isinstance(node, dict):
            if node.get("datePublished"):
                yield node["datePublished"]
            for v in node.values():
                yield from walk(v)
        elif isinstance(node, list):
            for v in node:
                yield from walk(v)
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            yield from walk(json.loads(script.string or ""))
        except ValueError:
            continue


def _readable_text(root, limit: int) -> str:
    """Text of root without <script>, <style>, <noscript> or <template> contents."""
    out, size = [], 0
    for text in root.find_all(string=True):
        if text.parent.name in ("script", "style", "noscript", "template"):
            continue
        out.append(str(text))
        size += len(text) + 1
        if size >= limit:
            break
    return " ".join(out)[:limit]


def _content_root(soup):
    return soup.find("article") or soup.find("main") or soup.body or soup


def find_published_date(source_html: str, url: str = "") -> tuple[str | None, str]:
    """When the page says it was published: (YYYY-MM-DD or None, where it was found)."""
    soup = BeautifulSoup(source_html, "html.parser")
    root = _content_root(soup)

    def meta():
        found = {}
        for el in soup.find_all("meta", content=True):
            for key in ("property", "name", "itemprop"):
                k = (el.get(key) or "").lower()
                if k and k not in found:
                    found[k] = el["content"]
        return next((d for d in (to_iso_date(found.get(k)) for k in DATE_META) if d), None)

    def structured():
        return next((d for d in map(to_iso_date, _json_ld_dates(soup)) if d), None)

    def date_published_element():
        el = soup.find(attrs={"itemprop": "datePublished"}) or soup.find("time", attrs={"pubdate": True})
        return el and to_iso_date(el.get("datetime") or el.get("content") or el.get_text())

    def page_text():
        head = _readable_text(root, 5000)
        m = re.search(r"(?:published|posted)(?:\s+on)?\s*[:\s]\s*[^\n]{0,40}", head, re.I)
        return m and to_iso_date(m.group(0))

    def time_element():
        el = root.find("time", datetime=True) or soup.find("time", datetime=True)
        return el and to_iso_date(el["datetime"])

    def from_url():
        m = re.search(r"/((?:19|20)\d{2})/(\d{1,2})/(\d{1,2})(?:/|$)", url or "")
        return m and _valid_date(*m.groups())

    def month_in_text():
        # Last: a bare "August 2026" right under the title. Month precision only.
        return to_iso_month(" ".join(_readable_text(root, 3000).split())[:600])

    for source, find in (("meta tag", meta), ("structured data", structured),
                         ("datePublished element", date_published_element), ("page text", page_text),
                         ("time element", time_element), ("URL", from_url), ("month in page text", month_in_text)):
        try:
            date = find()
        except Exception:
            date = None
        if date:
            return date, source
    return None, "none"


MIN_FIGURE_PX = 150
URL_ATTRS = ["src", "srcset", "data-src", "data-srcset", "data-original", "data-lazy-src"]
NOT_CONTENT = re.compile(r"logo|related|featured|promo|subscri|newsletter|advert|sponsor|banner|barrier|paywall|comment|avatar", re.I)
IMAGE_FILE = re.compile(r"\.(png|jpe?g|gif|webp|avif|svg)$", re.I)
BLOCK_TAGS = ["p", "li", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre"]


def _url_keys(img, base: str) -> set[str]:
    keys = set()

    def add(raw):
        if not raw or raw.startswith("data:"):
            return
        absolute = urljoin(base, raw.strip()).split("#")[0]
        keys.add(absolute)
        inner = parse_qs(urlparse(absolute).query).get("url")
        if inner:
            add(inner[0])

    picture = img.find_parent("picture")
    nodes = [img] + (picture.find_all("source") if picture else [])
    for node in nodes:
        for attr in URL_ATTRS:
            value = node.get(attr)
            if not value:
                continue
            if "srcset" in attr:
                for part in value.split(","):
                    add(part.strip().split(" ")[0] if part.strip() else "")
            else:
                add(value)
    return keys


def _norm(text: str) -> str:
    return " ".join((text or "").split())


def _class_chain(el, stop) -> str:
    parts = []
    while el is not None and el is not stop and getattr(el, "name", None):
        parts.append(" ".join(el.get("class") or []))
        parts.append(el.get("id") or "")
        el = el.parent
    return " ".join(parts)


def _is_content_sized(img) -> bool:
    if img.find_parent("figure"):
        return True
    try:
        return int(str(img.get("width") or "0").rstrip("px")) >= MIN_FIGURE_PX
    except ValueError:
        return False


def _links_away(img, base: str) -> bool:
    a = img.find_parent("a", href=True)
    if not a or a["href"].startswith("#"):
        return False
    return not IMAGE_FILE.search(urlparse(urljoin(base, a["href"])).path)


def _content_images(source, order, out, base):
    """Content images of the source page: [(img, keys)], one per distinct picture."""
    paras = [t for t in (_norm(p.get_text()) for p in out.find_all(["p", "li"])) if len(t) >= 40]
    root, lo, hi = _content_root(source), None, None
    if paras:
        sources = source.find_all(["p", "li"])
        first = next((p for p in sources if _norm(p.get_text()).startswith(paras[0][:60])), None)
        last = first and next((p for p in sources if order[id(p)] >= order[id(first)]
                               and _norm(p.get_text()).startswith(paras[-1][:60])), None)
        if first and last:
            lo = order[id(first)]
            descendants = last.find_all(True)
            hi = order[id(descendants[-1])] if descendants else order[id(last)]
            root = next((a for a in first.parents if last in a.descendants), source)
    seen, found = set(), []
    for img in root.find_all("img"):
        if lo is not None and not lo <= order[id(img)] <= hi:
            continue
        if img.find_parent(["nav", "header", "footer", "aside", "noscript"]):
            continue
        if not _is_content_sized(img) or _links_away(img, base) or NOT_CONTENT.search(_class_chain(img, root)):
            continue
        keys = _url_keys(img, base)
        if not keys or keys & seen:
            continue
        seen |= keys
        found.append((img, keys))
    return found


def _kept_keys(out, base):
    kept = set()
    for img in out.find_all("img"):
        kept |= _url_keys(img, base)
    return kept


def _doc_order(soup):
    return {id(el): i for i, el in enumerate(soup.find_all(True))}


def find_lost_images(source_html: str, content: str, url: str) -> dict:
    """Content images of the page missing from the extracted HTML: {total, lost, missing}."""
    source = BeautifulSoup(source_html, "html.parser")
    out = BeautifulSoup(content, "html.parser")
    kept = _kept_keys(out, url)
    images = _content_images(source, _doc_order(source), out, url)
    missing = [
        _norm(img.get("alt") or sorted(keys)[0].split("/")[-1].split("?")[0])[:80]
        for img, keys in images if not keys & kept
    ]
    return {"total": len(images), "lost": len(missing), "missing": missing}


KEEP_ATTRS = {"img": ["src", "srcset", "alt", "width", "height"], "source": ["srcset", "type", "media"], "a": ["href"]}


def _clean_figure(figure, base):
    fig = BeautifulSoup(str(figure), "html.parser").find("figure")
    for junk in fig.find_all(["script", "style", "noscript", "button", "iframe", "template"]):
        junk.decompose()
    if fig.find("img"):
        for svg in fig.find_all("svg"):
            svg.decompose()
    for el in [fig] + fig.find_all(True):
        if el.name == "img":
            if (not el.get("src") or el["src"].startswith("data:")) and el.get("data-src"):
                el["src"] = el["data-src"]
            if not el.get("srcset") and el.get("data-srcset"):
                el["srcset"] = el["data-srcset"]
        keep = KEEP_ATTRS.get(el.name, [])
        el.attrs = {k: v for k, v in el.attrs.items() if k in keep}
        for attr in ("src", "href"):
            if el.get(attr) and not el[attr].startswith("data:"):
                el[attr] = urljoin(base, el[attr])
        if el.get("srcset"):
            el["srcset"] = ", ".join(
                " ".join([urljoin(base, p.split()[0])] + p.split()[1:]) for p in el["srcset"].split(",") if p.strip()
            )
    return fig


def rescue_figures(source_html: str, content: str, url: str) -> tuple[str, int]:
    """Put back <figure>s the extraction dropped, after the last paragraph before each that survived."""
    source = BeautifulSoup(source_html, "html.parser")
    order = _doc_order(source)
    out = BeautifulSoup(content, "html.parser")
    kept = _kept_keys(out, url)
    figures = []
    for img, keys in _content_images(source, order, out, url):
        figure = img.find_parent("figure")
        if figure is not None and not keys & kept and all(figure is not f for f in figures):
            figures.append(figure)
    if not figures:
        return content, 0

    out_blocks = {}
    for el in out.find_all(BLOCK_TAGS):
        t = _norm(el.get_text())[:60]
        if len(t) >= 15 and t not in out_blocks:
            out_blocks[t] = el
    captions = out.find_all(["figcaption", "p"])
    source_blocks = source.find_all(BLOCK_TAGS)
    last_placed, rescued = {}, 0
    for figure in figures:
        caption_el = figure.find("figcaption")
        caption = _norm(caption_el.get_text())[:60] if caption_el else ""
        kept_caption = len(caption) >= 15 and next(
            (c for c in captions if _norm(c.get_text()).startswith(caption)), None)
        fig = _clean_figure(figure, url)
        if kept_caption:
            if fig.find("figcaption"):
                fig.find("figcaption").decompose()
            kept_caption.insert_before(fig)
            rescued += 1
            continue
        anchor = None
        for block in reversed(source_blocks):
            if order[id(block)] >= order[id(figure)] or figure in block.parents:
                continue
            anchor = out_blocks.get(_norm(block.get_text())[:60])
            if anchor is not None:
                break
        if anchor is None:
            continue
        target = anchor.find_parent(["ul", "ol", "blockquote", "table"]) or anchor
        after = last_placed.get(id(target), target)
        after.insert_after(fig)
        last_placed[id(target)] = fig
        rescued += 1
    return (str(out) if rescued else content), rescued


def date_line(published: str | None) -> str:
    """The line under the title: the publication date, or that there is none. Never today's date."""
    shown = format_date(published or "")
    return f"Published {shown}" if shown else "Publication date not found"


def dropped_note(images: dict, url: str) -> str:
    """A boxed line on page 1 when extraction lost figures, so the gap is never silent."""
    lost, total = images.get("lost", 0), images.get("total", 0)
    if not lost:
        return ""
    what = "figure was" if lost == 1 else "figures were"
    names = [n for n in images.get("missing", []) if n]
    listed = f" Missing: {html.escape('; '.join(names[:10]))}." if names else ""
    link = html.escape(url or "")
    return (f'\n<div class="dropped">{lost} of {total} {what} lost in extraction.{listed}'
            f' See the original: <a href="{link}">{link}</a></div>')


def extract_article(page_html: str, url: str) -> tuple[str, str]:
    """Extract article content and title using readability, putting back dropped figures."""
    page_html = protect_content(preserve_math(page_html), url)
    doc = Document(page_html, url=url)
    title = doc.title()
    # Strip common " - Site Name" or " | Site Name" suffixes
    title = re.split(r"\s*[|\-–—]\s*(?=[^|\-–—]*$)", title)[0].strip()
    content, _rescued = rescue_figures(page_html, doc.summary(), url)
    return title, content


def clean_html(content: str, title: str, url: str, source_html: str, font_size: str = "11pt") -> str:
    """Clean extracted HTML: fix relative URLs, add title block."""
    soup = BeautifulSoup(content, "html.parser")

    # Fix relative image URLs
    for img in soup.find_all("img"):
        src = img.get("src", "")
        if src and not src.startswith(("http://", "https://", "data:")):
            img["src"] = urljoin(url, src)
        # Remove srcset to avoid issues
        img.attrs.pop("srcset", None)

    # Fix relative link URLs
    for a in soup.find_all("a"):
        href = a.get("href", "")
        if href and not href.startswith(("http://", "https://", "mailto:", "#")):
            a["href"] = urljoin(url, href)

    # Author from the source; the publication date gets its own line.
    meta_parts = []
    source_soup = BeautifulSoup(source_html, "html.parser")
    published, _source = find_published_date(source_html, url)
    images = find_lost_images(source_html, content, url)
    if images["lost"]:
        print(f"Warning: {images['lost']} of {images['total']} figures lost in extraction: "
              f"{'; '.join(images['missing'])}", file=sys.stderr)

    for attr in ["author", "article:author"]:
        tag = source_soup.find("meta", {"property": attr}) or source_soup.find("meta", {"name": attr})
        if tag and tag.get("content"):
            meta_parts.append(tag["content"])
            break

    domain = urlparse(url).netloc.replace("www.", "")
    meta_parts.append(domain)
    meta_str = " · ".join(meta_parts)

    css = CLEAN_CSS.replace("font-size: 14pt", f"font-size: {font_size}")
    final_html = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>{css}</style>
{KATEX_HEAD}
</head>
<body>
<div class="title-block">
<h1>{html.escape(title)}</h1>
<div class="date">{date_line(published)}</div>
<div class="meta">{html.escape(meta_str)}</div>{dropped_note(images, url)}
</div>
{soup}
</body>
</html>"""
    return final_html


def to_pdf(html_str: str, output_path: str) -> None:
    """Render HTML to PDF using headless Chrome."""
    with tempfile.NamedTemporaryFile(suffix=".html", mode="w", delete=False, encoding="utf-8") as f:
        f.write(html_str)
        tmp_html = f.name
    try:
        output_abs = str(Path(output_path).resolve())
        result = subprocess.run(
            [
                CHROME,
                "--headless=new",
                f"--print-to-pdf={output_abs}",
                "--print-to-pdf-no-header",
                tmp_html,
            ],
            capture_output=True, text=True, timeout=30,
        )
        if not Path(output_abs).exists():
            print(f"Chrome PDF failed: {result.stderr}", file=sys.stderr)
            sys.exit(1)
    finally:
        Path(tmp_html).unlink(missing_ok=True)


def slugify(text: str) -> str:
    text = text.lower().strip()
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[\s_]+", "-", text)
    text = re.sub(r"-+", "-", text)
    return text[:80].strip("-")


NAME_MAX = 80


def sanitize_filename(title: str) -> str:
    # reMarkable Cloud rejects filenames containing reserved chars with HTTP 400.
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", title)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .-")
    if len(cleaned) > NAME_MAX:
        # Cut at a word boundary, then strip again: a cut that ends in a space
        # gives a name that exact-name lookups (rmapi get) cannot match.
        window = cleaned[:NAME_MAX + 1]
        cut = window.rsplit(" ", 1)[0] if " " in window else ""
        cleaned = (cut if len(cut) >= NAME_MAX // 2 else cleaned[:NAME_MAX]).strip(" .-")
    return cleaned or "untitled"


# --- The date on PDFs passed through as they are ---------------------------------
# A cover page would shift every page number, so the date goes in page 1's top margin.
# Needs pypdf; without it the PDF is uploaded unchanged.

ARXIV_ID_RE = re.compile(r"(?:\d{4}\.\d{4,}|[a-z][a-z0-9.-]*/\d{7})(?:v\d+)?$", re.I)


def arxiv_published(url: str) -> str | None:
    """First-version date of an arXiv paper from its abs/pdf URL, via the Atom API."""
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if host != "arxiv.org" and not host.endswith(".arxiv.org"):
        return None
    kind, _, paper_id = parsed.path.strip("/").partition("/")
    paper_id = re.sub(r"\.pdf$", "", paper_id, flags=re.I)
    if kind not in ("abs", "pdf", "html") or not ARXIV_ID_RE.fullmatch(paper_id):
        return None
    try:
        resp = requests.get("https://export.arxiv.org/api/query", params={"id_list": paper_id},
                            headers={"User-Agent": "remarkable-share/1.1 (personal metadata lookup)"}, timeout=10)
        m = re.search(r"<entry>.*?<published>(\d{4}-\d{2}-\d{2})", resp.text, re.S)
        return m.group(1) if m else None
    except requests.RequestException:
        return None


def pdf_creation_date(pdf_path: str, min_age_days: int = 7) -> str | None:
    """The PDF's /CreationDate, if at least a week old: a PDF made at download time carries today's date."""
    from datetime import datetime, timedelta
    try:
        from pypdf import PdfReader
        raw = str(PdfReader(pdf_path).metadata.get("/CreationDate") or "")
        m = re.match(r"^(?:D:)?(\d{4})(\d{2})(\d{2})", raw)
        created = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None
    except Exception:
        return None
    if created is None or datetime.now() - created < timedelta(days=min_age_days):
        return None
    return created.strftime("%Y-%m-%d")


def stamp_first_page(pdf_path: str, text: str, size: int = 9) -> bool:
    """Write text on a white band in page 1's top margin, in place. False if the PDF was left as it was."""
    try:
        from pypdf import PageObject, PdfReader, PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
        reader = PdfReader(pdf_path)
        if reader.is_encrypted:
            return False
        writer = PdfWriter(clone_from=reader)
        page = writer.pages[0]
        if int(page.get("/Rotate", 0) or 0) % 360:
            return False
        box = page.cropbox
        line = text.encode("latin-1", "replace").decode("latin-1")
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        text_w = 0.52 * size * len(line)
        x, y = float(box.left) + (float(box.width) - text_w) / 2, float(box.top) - size - 6
        ops = (f"q 1 g {x - 4:.2f} {y - 3:.2f} {text_w + 8:.2f} {size + 5:.2f} re f "
               f"BT /W2pDate {size} Tf 0 g {x:.2f} {y:.2f} Td ({escaped}) Tj ET Q")
        stream = DecodedStreamObject()
        stream.set_data(ops.encode("latin-1"))
        stamp = PageObject.create_blank_page(width=float(page.mediabox.width), height=float(page.mediabox.height))
        stamp[NameObject("/Contents")] = writer._add_object(stream)
        font = DictionaryObject({
            NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"), NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
        })
        stamp[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/W2pDate"): writer._add_object(font)}),
        })
        page.merge_page(stamp)
        tmp = f"{pdf_path}.stamp-tmp"
        with open(tmp, "wb") as f:
            writer.write(f)
        Path(tmp).replace(pdf_path)
        return True
    except Exception as exc:
        print(f"Could not stamp the date on page 1: {type(exc).__name__}: {exc}", file=sys.stderr)
        return False


def stamp_pdf_date(pdf_path: str, url: str) -> str:
    """Stamp the publication date (arXiv's first version, else an old enough /CreationDate) on page 1."""
    published = arxiv_published(url)
    if published:
        text = f"Published {format_date(published)} · arXiv"
    else:
        created = pdf_creation_date(pdf_path)
        text = f"PDF dated {format_date(created)}" if created else "Publication date not found"
    stamp_first_page(pdf_path, text)
    return text


def send_to_remarkable(pdf_path: str, folder: str = "/") -> bool:
    """Upload PDF to reMarkable via rmapi."""
    import os
    os.environ.setdefault("RMAPI_FORCE_SCHEMA_VERSION", "4")
    try:
        if folder != "/":
            subprocess.run(["rmapi", "mkdir", folder], capture_output=True)
        result = subprocess.run(
            ["rmapi", "put", pdf_path, folder],
            capture_output=True, text=True, timeout=60,
        )
        if result.returncode == 0:
            print(f"Sent to reMarkable: {folder}")
            return True
        else:
            print(f"rmapi error: {result.stderr.strip()}", file=sys.stderr)
            return False
    except FileNotFoundError:
        print("rmapi not found", file=sys.stderr)
        return False


def main():
    parser = argparse.ArgumentParser(description="Convert web article to clean PDF")
    parser.add_argument("url", help="URL of the article")
    parser.add_argument("-o", "--output", help="Output PDF path (default: auto-named)")
    parser.add_argument("--rm", action="store_true", help="Send to reMarkable via rmapi")
    parser.add_argument("--rm-folder", default="/", help="reMarkable folder (default: /)")
    parser.add_argument("--no-images", action="store_true", help="Strip images")
    parser.add_argument("--font-size", default="14pt", help="Body font size (default: 14pt)")
    args = parser.parse_args()

    doc_id = google_doc_id(args.url)
    if doc_id:
        print(f"Fetching Google Doc export: {doc_id}")
        raw_html = fetch_google_doc(doc_id)
        print("Extracting Google Doc content...")
        title, content = extract_google_doc(raw_html)
    else:
        print(f"Fetching: {args.url}")
        raw_html = fetch_page(args.url)
        print("Extracting article content...")
        title, content = extract_article(raw_html, args.url)
    print(f"Title: {title}")

    final_html = clean_html(content, title, args.url, raw_html, font_size=args.font_size)

    if args.no_images:
        soup = BeautifulSoup(final_html, "html.parser")
        for img in soup.find_all("img"):
            img.decompose()
        final_html = str(soup)

    if args.output:
        output_path = args.output
    else:
        output_path = f"{slugify(title)}.pdf"

    print(f"Rendering PDF: {output_path}")
    to_pdf(final_html, output_path)
    print(f"Done: {output_path}")

    if args.rm:
        send_to_remarkable(output_path, args.rm_folder)


if __name__ == "__main__":
    main()
