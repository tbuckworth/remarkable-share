#!/usr/bin/env python3
"""Native messaging host for Send to reMarkable Chrome extension.

Receives JSON messages from Chrome, renders clean PDFs with headless Chrome,
uploads to reMarkable via rmapi.
Protocol: 4-byte little-endian length prefix + JSON message.
"""

import base64
import html
import http.client
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import unquote, urlencode, urlparse

# Chrome launches native hosts without the user's PATH
os.environ["PATH"] = os.path.expanduser("~/bin") + ":/opt/homebrew/bin:/usr/local/bin:" + os.environ.get("PATH", "")
# reMarkable Cloud rejects v3 root index writes since April 2026
os.environ["RMAPI_FORCE_SCHEMA_VERSION"] = "4"

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
# rmapi names the document after the file, so the PDF must sit at <dir>/<doc name>.pdf.
PDF_DIR = "/tmp"

# Why-note provenance written into every uploaded PDF's document-info dictionary,
# for the desktop's nightly reader of the reMarkable cloud copies.
MODES = ("auto", "work", "personal")
NOTE_MAX_CHARS = 500

ARXIV_ID_RE = re.compile(
    r"(?:\d{4}\.\d{4,}|[a-z][a-z0-9.-]*/\d{7})(?:v\d+)?$",
    re.IGNORECASE,
)
ATOM_NS = "http://www.w3.org/2005/Atom"

CLEAN_CSS = """
@page { size: A4; margin: 0; }
body {
    font-family: Georgia, 'Times New Roman', serif;
    font-size: 14pt; line-height: 1.5; color: #000;
    max-width: 100%; margin: 0; padding: 1.5cm 1.2cm;
}
h1 { font-size: 18pt; margin: 0 0 0.5em 0; line-height: 1.2; }
h2 { font-size: 14pt; margin: 1.2em 0 0.4em 0; }
h3 { font-size: 12pt; margin: 1em 0 0.3em 0; }
p { margin: 0.5em 0; text-align: justify; }
img { max-width: 100%; height: auto; margin: 0.5em 0; }
figure { margin: 0.5em 0; }
figcaption { font-size: 9pt; color: #444; font-style: italic; }
blockquote {
    border-left: 2pt solid #666; margin: 0.5em 0; padding: 0.2em 0 0.2em 0.8em; font-style: italic;
}
pre, code { font-family: 'Courier New', monospace; font-size: 9pt; background: #f5f5f5; padding: 0.1em 0.3em; }
pre { padding: 0.5em; white-space: pre-wrap; }
table { border-collapse: collapse; width: 100%; margin: 0.5em 0; }
th, td { border: 1px solid #ccc; padding: 0.3em 0.5em; font-size: 10pt; }
th { background: #f0f0f0; font-weight: bold; }
a { color: #000; text-decoration: underline; }
ul, ol { margin: 0.5em 0; padding-left: 1.5em; }
li { margin: 0.2em 0; }
.title-block { margin-bottom: 1em; border-bottom: 1px solid #ccc; padding-bottom: 0.5em; }
.title-block .meta { font-size: 9pt; color: #666; margin-top: 0.3em; }
.title-block .why { font-size: 11pt; font-style: italic; margin-top: 0.3em; }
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


def log(message):
    # stdout carries the native-messaging protocol; diagnostics must go to stderr.
    print(f"web2pdf_host: {message}", file=sys.stderr, flush=True)


def read_message():
    raw_length = sys.stdin.buffer.read(4)
    if len(raw_length) < 4:
        return None
    length = struct.unpack("<I", raw_length)[0]
    data = sys.stdin.buffer.read(length)
    return json.loads(data)


def send_message(msg):
    encoded = json.dumps(msg).encode("utf-8")
    sys.stdout.buffer.write(struct.pack("<I", len(encoded)))
    sys.stdout.buffer.write(encoded)
    sys.stdout.buffer.flush()


def get_folders():
    result = subprocess.run(["rmapi", "ls", "/"], capture_output=True, text=True, timeout=15)
    folders = []
    for line in result.stdout.strip().splitlines():
        if line.startswith("[d]"):
            name = line.split("\t", 1)[-1].strip()
            if name:
                folders.append(name)
    folders.sort()
    return folders


MONTH_ABBR = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
# A full date, or a month alone (2026-08) when the page gives no day.
ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})(?:-(\d{2}))?$")
DATE_LABELS = ("Published", "Sent")


def clean_published(value):
    """A YYYY-MM-DD (or month-only YYYY-MM) date from the extension, or "" for anything else."""
    m = ISO_DATE_RE.match(str(value or "").strip())
    if not m or not 1 <= int(m.group(2)) <= 12 or (m.group(3) and not 1 <= int(m.group(3)) <= 31):
        return ""
    return m.group(0)


def format_date(iso):
    """2025-12-18 -> 18 Dec 2025, without depending on the locale."""
    m = ISO_DATE_RE.match(iso or "")
    if not m:
        return ""
    month = f"{MONTH_ABBR[int(m.group(2)) - 1]} {m.group(1)}"
    return f"{int(m.group(3))} {month}" if m.group(3) else month


def date_line(published, label="Published"):
    """What goes under the title: the publication date, or that there is none. Never today's date."""
    label = label if label in DATE_LABELS else "Published"
    shown = format_date(clean_published(published))
    if shown:
        return f"{label} {shown}"
    return "Sent date not found" if label == "Sent" else "Publication date not found"


def dropped_note(images, source_url):
    """A boxed line on page 1 when extraction lost figures, so the gap is never silent."""
    lost, total = images.get("lost", 0), images.get("total", 0)
    if not lost:
        return ""
    what = "figure was" if lost == 1 else "figures were"
    link = html.escape(source_url or "")
    where = f' See the original: <a href="{link}">{link}</a>' if link else ""
    names = [n for n in images.get("missing", []) if n]
    listed = f" Missing: {html.escape('; '.join(names))}." if names else ""
    return f'\n<div class="dropped">{lost} of {total} {what} lost in extraction.{listed}{where}</div>'


def build_html(html_content, title, meta, note="", published="", date_label="Published", images=None, source_url=""):
    """The page headless Chrome prints: title block, then the extracted content."""
    # Email subjects routinely contain & and <, which would corrupt the markup.
    safe_title = html.escape(title or "")
    safe_meta = html.escape(meta or "")
    note = (note or "").strip()
    why = f'\n<div class="why">Why: {html.escape(note)}</div>' if note else ""
    date = html.escape(date_line(published, date_label))
    dropped = dropped_note(images or {}, source_url)

    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><style>{CLEAN_CSS}</style>
{KATEX_HEAD}
</head>
<body>
<div class="title-block">
<h1>{safe_title}</h1>
<div class="date">{date}</div>
<div class="meta">{safe_meta}</div>{why}{dropped}
</div>
{html_content}
</body></html>"""


def render_pdf(html_content, title, meta, output_path, note="", **title_block):
    """Render clean HTML to PDF using headless Chrome."""
    full_html = build_html(html_content, title, meta, note, **title_block)

    with tempfile.NamedTemporaryFile(suffix=".html", mode="w", delete=False, encoding="utf-8") as f:
        f.write(full_html)
        tmp_html = f.name

    try:
        subprocess.run(
            [CHROME, "--headless=new", "--force-device-scale-factor=2.35", f"--print-to-pdf={output_path}", "--print-to-pdf-no-header", tmp_html],
            capture_output=True, text=True, timeout=60,
        )
        if not Path(output_path).exists():
            raise RuntimeError("Chrome PDF rendering failed")
    finally:
        Path(tmp_html).unlink(missing_ok=True)


def clean_note(note):
    """One line, bounded: the popup's input is single-line, but don't trust it."""
    return " ".join(str(note or "").split())[:NOTE_MAX_CHARS]


def clean_mode(mode):
    mode = str(mode or "").strip().lower()
    return mode if mode in MODES else "auto"


def clean_sent_at(sent_at, now=None):
    """ISO 8601 with a numeric UTC offset (2026-10-29T11:09:05+00:00).

    Python before 3.11 can't parse a trailing Z, and the reader may run on one, so
    normalise whatever the extension sent. Missing, naive or garbled -> host's now.
    """
    if sent_at:
        try:
            parsed = datetime.fromisoformat(re.sub(r"[Zz]$", "+00:00", str(sent_at).strip()))
            if parsed.tzinfo is not None:
                return parsed.isoformat(timespec="seconds")
        except ValueError:
            pass
    return (now or datetime.now().astimezone()).isoformat(timespec="seconds")


def read_provenance(msg, fallback_url=""):
    """Note, mode, source URL and send time from an upload message, cleaned."""
    return {
        "note": clean_note(msg.get("note")),
        "mode": clean_mode(msg.get("mode")),
        "source_url": str(msg.get("source_url") or fallback_url or ""),
        "sent_at": clean_sent_at(msg.get("sent_at")),
        # Filled in by the extension for articles, by the host for direct PDFs.
        "published": clean_published(msg.get("published")),
    }


def read_images(msg):
    """The extension's count of figures the extraction dropped."""
    def count(key):
        try:
            return max(0, int(msg.get(key) or 0))
        except (TypeError, ValueError):
            return 0
    missing = msg.get("images_missing") or []
    if not isinstance(missing, list):
        missing = []
    return {
        "total": count("images_total"),
        "lost": count("images_lost"),
        "missing": [" ".join(str(m).split())[:80] for m in missing[:10]],
    }


def pdf_info(prov):
    """Document-info entries for a provenance dict. /Title is deliberately absent."""
    info = {
        "/Web2pdfNote": prov["note"],
        "/Web2pdfMode": prov["mode"],
        "/Web2pdfUrl": prov["source_url"],
        "/Web2pdfSentAt": prov["sent_at"],
        "/Web2pdfPublished": prov.get("published", ""),
    }
    if prov["note"]:
        info["/Subject"] = prov["note"]
    return info


def write_pdf_metadata(pdf_path, info):
    """Merge info into the PDF's document-info dictionary, in place.

    Existing entries (/Title, /Author, ...) are kept. Returns None on success, or a
    warning string when the PDF was left untouched: metadata is a nice-to-have and
    must never block the upload.
    """
    try:
        from pypdf import PdfReader, PdfWriter
    except ImportError:
        warning = f"pypdf not importable by {sys.executable}; uploaded without why-note metadata"
        log(warning)
        return warning

    tmp_path = f"{pdf_path}.meta-tmp"
    try:
        reader = PdfReader(pdf_path)
        if reader.is_encrypted:
            raise ValueError("PDF is encrypted")
        writer = PdfWriter(clone_from=reader)
        writer.add_metadata(info)
        with open(tmp_path, "wb") as f:
            writer.write(f)
        os.replace(tmp_path, pdf_path)
        return None
    except Exception as e:
        Path(tmp_path).unlink(missing_ok=True)
        warning = f"could not write PDF metadata ({type(e).__name__}: {e}); uploaded without it"
        log(warning)
        return warning


def put_pdf(pdf_path, doc_name, folder, prov, stamp_text=""):
    """Stamp the why-note metadata (and, for direct PDFs, the date on page 1), then hand the PDF to rmapi."""
    warnings = []
    if stamp_text:
        warnings.append(stamp_first_page(pdf_path, stamp_text))
    warnings.append(write_pdf_metadata(pdf_path, pdf_info(prov)))
    warning = "; ".join(w for w in warnings if w) or None
    result = subprocess.run(
        ["rmapi", "put", pdf_path, folder],
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0:
        return {"error": f"rmapi failed: {result.stderr.strip()}"}
    response = {"status": "ok", "title": doc_name}
    if warning:
        response["warning"] = warning
    return response


NAME_MAX = 80


def sanitize_filename(title):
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


def arxiv_id_from_url(url):
    """Return the identifier from an arXiv abstract/PDF URL, if present."""
    try:
        parsed = urlparse(url)
        hostname = (parsed.hostname or "").lower()
        if hostname != "arxiv.org" and not hostname.endswith(".arxiv.org"):
            return None

        path = unquote(parsed.path).strip("/")
        kind, separator, paper_id = path.partition("/")
        if separator != "/" or kind.lower() not in {"abs", "html", "pdf"}:
            return None
        paper_id = re.sub(r"\.pdf$", "", paper_id, flags=re.IGNORECASE)
        return paper_id if ARXIV_ID_RE.fullmatch(paper_id) else None
    except (TypeError, ValueError):
        return None


def arxiv_title_from_url(url, opener=urllib.request.urlopen):
    """Resolve an arXiv URL to its article title via the documented Atom API."""
    return arxiv_entry_from_url(url, opener)["title"]


def arxiv_entry_from_url(url, opener=urllib.request.urlopen):
    """Title and first-version date (YYYY-MM-DD) of an arXiv paper; None for each one not found."""
    entry = {"title": None, "published": None}
    paper_id = arxiv_id_from_url(url)
    if not paper_id:
        return entry

    api_url = "https://export.arxiv.org/api/query?" + urlencode({"id_list": paper_id})
    request = urllib.request.Request(
        api_url,
        headers={"User-Agent": "remarkable-share/1.1 (personal metadata lookup)"},
    )
    try:
        with opener(request, timeout=10) as response:
            root = ET.fromstring(response.read())
    except (ET.ParseError, OSError, TimeoutError, ValueError):
        return entry

    title = root.findtext(f"{{{ATOM_NS}}}entry/{{{ATOM_NS}}}title", default="")
    published = root.findtext(f"{{{ATOM_NS}}}entry/{{{ATOM_NS}}}published", default="")
    entry["title"] = " ".join(title.split()) or None
    entry["published"] = clean_published(published[:10]) or None
    return entry


# A PDF's own creation date stands in for a publication date only when it is clearly
# older than the send: a PDF generated on the fly at download time carries today's date.
PDF_DATE_MIN_AGE = timedelta(days=7)


def pdf_creation_date(pdf_path, now=None):
    """The PDF's /CreationDate as YYYY-MM-DD, if it is at least a week old; else None."""
    try:
        from pypdf import PdfReader
        raw = str(PdfReader(pdf_path).metadata.get("/CreationDate") or "")
    except Exception:
        return None
    m = re.match(r"^(?:D:)?(\d{4})(\d{2})(\d{2})", raw)
    if not m:
        return None
    try:
        created = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    if (now or datetime.now()) - created < PDF_DATE_MIN_AGE:
        return None
    return created.strftime("%Y-%m-%d")


def pdf_date_stamp(published, source):
    """The line stamped on page 1 of a direct PDF."""
    shown = format_date(published)
    if not shown:
        return "Publication date not found"
    return f"Published {shown} · arXiv" if source == "arxiv" else f"PDF dated {shown}"


def stamp_first_page(pdf_path, text, size=9):
    """Write text in the top margin of page 1, on a white band, in place. No page is added,
    so page numbers stay as they were. Returns None, or a warning when the PDF was left as it was."""
    try:
        from pypdf import PageObject, PdfReader, PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
    except ImportError:
        return f"pypdf not importable by {sys.executable}; date not stamped on page 1"

    tmp_path = f"{pdf_path}.stamp-tmp"
    try:
        reader = PdfReader(pdf_path)
        if reader.is_encrypted:
            raise ValueError("PDF is encrypted")
        writer = PdfWriter(clone_from=reader)
        page = writer.pages[0]
        if int(page.get("/Rotate", 0) or 0) % 360:
            raise ValueError("page 1 is rotated")
        box = page.cropbox
        left, top, width = float(box.left), float(box.top), float(box.width)
        line = text.encode("latin-1", "replace").decode("latin-1")
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        text_w = 0.52 * size * len(line)  # Helvetica's average advance, near enough to centre
        x, y = left + (width - text_w) / 2, top - size - 6
        ops = (f"q 1 g {x - 4:.2f} {y - 3:.2f} {text_w + 8:.2f} {size + 5:.2f} re f "
               f"BT /W2pDate {size} Tf 0 g {x:.2f} {y:.2f} Td ({escaped}) Tj ET Q")
        stream = DecodedStreamObject()
        stream.set_data(ops.encode("latin-1"))
        stamp = PageObject.create_blank_page(width=float(page.mediabox.width), height=float(page.mediabox.height))
        stamp[NameObject("/Contents")] = writer._add_object(stream)
        font = DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
            NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
        })
        stamp[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/W2pDate"): writer._add_object(font)}),
        })
        page.merge_page(stamp)
        with open(tmp_path, "wb") as f:
            writer.write(f)
        os.replace(tmp_path, pdf_path)
        return None
    except Exception as e:
        Path(tmp_path).unlink(missing_ok=True)
        warning = f"could not stamp the date on page 1 ({type(e).__name__}: {e})"
        log(warning)
        return warning


# urllib's default User-Agent, "Python-urllib/3.x", is refused outright by some CDNs:
# Cloudflare in front of assets.claude.com answered it with 403 Forbidden (Dec 2026),
# while browsers, curl and any other name got the PDF.
DOWNLOAD_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; remarkable-share/1.1)",
    "Accept": "application/pdf,*/*;q=0.8",
}
DOWNLOAD_TIMEOUT = 60


def download_pdf(url, dest, opener=None):
    """Save the PDF at url to dest. Returns None, or an error for the popup.

    A response that is not a PDF (a login page, a bot check) is an error too:
    rmapi would otherwise upload it as a broken document.
    """
    opener = opener or urllib.request.urlopen
    host = urlparse(url).hostname or url
    request = urllib.request.Request(url, headers=DOWNLOAD_HEADERS)
    try:
        with opener(request, timeout=DOWNLOAD_TIMEOUT) as response, open(dest, "wb") as f:
            shutil.copyfileobj(response, f)
            # Bytes still owed by Content-Length: a dropped connection ends the copy
            # without an error (urlretrieve raised ContentTooShortError here).
            missing = getattr(response, "length", None)
    except urllib.error.HTTPError as e:
        return f"{host} refused the PDF download (HTTP {e.code} {e.reason})"
    except (OSError, ValueError, http.client.HTTPException) as e:
        return f"could not download the PDF from {host} ({type(e).__name__}: {e})"
    if missing:
        return f"the PDF download from {host} was cut off ({missing} bytes short)"
    with open(dest, "rb") as f:
        if b"%PDF-" not in f.read(1024):
            return f"{host} sent a web page, not a PDF (a login or bot check?)"
    return None


def upload_pdf(url=None, data=None, title="untitled", folder="/", prov=None):
    """Upload a PDF to reMarkable. Accepts a URL or base64-encoded data.

    The PDF itself is not altered beyond its metadata: a cover page would shift
    every page number.
    """
    prov = dict(prov or read_provenance({}, fallback_url=url))
    arxiv = arxiv_entry_from_url(url) if url else {"title": None, "published": None}
    title = arxiv["title"] or title
    clean_title = sanitize_filename(title)

    if folder != "/":
        subprocess.run(["rmapi", "mkdir", folder], capture_output=True)
    ls_result = subprocess.run(["rmapi", "ls", folder], capture_output=True, text=True, timeout=15)
    existing = {line.split("\t", 1)[-1].strip() for line in ls_result.stdout.strip().splitlines()}
    doc_name = clean_title
    n = 2
    while doc_name in existing:
        doc_name = f"{clean_title} (v{n})"
        n += 1

    pdf_path = os.path.join(PDF_DIR, f"{doc_name}.pdf")
    try:
        if data:
            Path(pdf_path).write_bytes(base64.b64decode(data))
        elif url:
            parsed = urlparse(url)
            if parsed.scheme == "file":
                local_path = unquote(parsed.path)
                shutil.copy2(local_path, pdf_path)
            else:
                error = download_pdf(url, pdf_path)
                if error:
                    return {"error": error}
        else:
            return {"error": "No URL or data provided"}

        if not Path(pdf_path).exists() or Path(pdf_path).stat().st_size == 0:
            return {"error": "Failed to retrieve PDF"}

        if arxiv["published"]:
            prov["published"], source = arxiv["published"], "arxiv"
        else:
            prov["published"], source = pdf_creation_date(pdf_path) or "", "pdf"
        return put_pdf(pdf_path, doc_name, folder, prov, stamp_text=pdf_date_stamp(prov["published"], source))
    finally:
        Path(pdf_path).unlink(missing_ok=True)


def upload(title, html_content, meta, folder="/", prov=None, date_label="Published", images=None):
    prov = prov or read_provenance({})
    clean_title = sanitize_filename(title)

    # Check for duplicate names
    if folder != "/":
        subprocess.run(["rmapi", "mkdir", folder], capture_output=True)
    ls_result = subprocess.run(["rmapi", "ls", folder], capture_output=True, text=True, timeout=15)
    existing = {line.split("\t", 1)[-1].strip() for line in ls_result.stdout.strip().splitlines()}
    doc_name = clean_title
    n = 2
    while doc_name in existing:
        doc_name = f"{clean_title} (v{n})"
        n += 1

    pdf_path = os.path.join(PDF_DIR, f"{doc_name}.pdf")
    try:
        render_pdf(
            html_content, title, meta, pdf_path, note=prov["note"],
            published=prov["published"], date_label=date_label,
            images=images, source_url=prov["source_url"],
        )
        return put_pdf(pdf_path, doc_name, folder, prov)
    finally:
        Path(pdf_path).unlink(missing_ok=True)


def main():
    msg = read_message()
    if not msg:
        send_message({"error": "no message received"})
        return

    try:
        action = msg.get("action", "")
        if action == "folders":
            send_message({"folders": get_folders()})
        elif action == "upload_pdf":
            result = upload_pdf(
                url=msg.get("url"), data=msg.get("data"),
                title=msg.get("title", "untitled"),
                folder=msg.get("folder", "/"),
                prov=read_provenance(msg, fallback_url=msg.get("url")),
            )
            send_message(result)
        elif action == "upload":
            result = upload(
                msg["title"], msg["content"], msg.get("meta", ""),
                msg.get("folder", "/"),
                prov=read_provenance(msg),
                date_label=msg.get("date_label", "Published"),
                images=read_images(msg),
            )
            send_message(result)
        else:
            send_message({"error": f"unknown action: {action}"})
    except Exception as e:
        send_message({"error": str(e)})


if __name__ == "__main__":
    main()
