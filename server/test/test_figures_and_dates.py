"""Figures Readability drops, the publication date, and names cut at 80 characters.

The fixture copies the shape of openai.com's markup (Tailwind classes holding
"--header-h" on every <figure> and <h2>, captions outside the figure), which made the
extraction drop every figure and heading in Dec 2026. Synthetic text throughout.
"""

import contextlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path

from bs4 import BeautifulSoup

WEB2PDF_PATH = Path(__file__).parents[1] / "web2pdf.py"
SPEC = importlib.util.spec_from_file_location("web2pdf", WEB2PDF_PATH)
W = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(W)

URL = "https://openai.example/safety/post/"
SCROLL = "scroll-mt-[calc(var(--page-top-space,var(--header-h))+var(--toc-button-h))]"


def para(n):
    return (f"<p>Paragraph {n} of the article body, long enough to count as real prose "
            f"for Readability's scoring of the page and then some more words.</p>")


def tailwind_page(published="Published: December 18, 2025"):
    return f"""<!DOCTYPE html><html><head><title>Post title</title></head><body>
    <header class="site-header"><nav><a href="/">Home</a></nav></header>
    <main><article>
      <h1 class="text-h3">Post title</h1><p>{published}</p>
      {para(1)}{para(2)}
      <h2 class="text-h3 {SCROLL}">First section</h2>
      {para(3)}
      <figure class="max-w-container grid {SCROLL}"><div><img alt="Pipeline overview" width="1600"
        src="/_next/image?url=https%3A%2F%2Fcdn.example%2Ffig1.png&amp;w=3840"></div></figure>
      <div><p>Figure 1: An overview of the pipeline, with enough words to be a caption.</p></div>
      {para(4)}
      <h2 class="text-h3 {SCROLL}">Second section</h2>
      {para(5)}
      <figure class="max-w-container grid {SCROLL}"><img alt="Measurements" width="1600"
        src="/_next/image?url=https%3A%2F%2Fcdn.example%2Ffig3.png&amp;w=3840"></figure>
      <div><p>Figure 3: We display measurements across four evaluation settings here.</p></div>
      {para(6)}{para(7)}
    </article></main></body></html>"""


def count(html, tag):
    return len(BeautifulSoup(html, "html.parser").find_all(tag))


class FigureTests(unittest.TestCase):
    def test_figures_and_headings_survive_extraction(self):
        _title, content = W.extract_article(tailwind_page(), URL)
        self.assertEqual(count(content, "img"), 2)
        self.assertEqual(count(content, "h2"), 2)
        self.assertIn("Figure 3: We display", BeautifulSoup(content, "html.parser").get_text())

    def test_protect_content_only_touches_content_tags(self):
        page = f'<div class="sidebar md:flex"><figure class="wide {SCROLL}"><img class="a [b]"></figure><p class="lg:x">y</p></div>'
        soup = BeautifulSoup(W.protect_content(page), "html.parser")
        self.assertEqual(soup.figure["class"], ["wide"])
        self.assertEqual(soup.img["class"], ["a"])
        self.assertEqual(soup.p["class"], ["lg:x"])
        self.assertEqual(soup.div["class"], ["sidebar", "md:flex"])

    def test_caption_links_to_the_image_file_are_dropped(self):
        page = f"""<html><body><main><article><h1>Report</h1>{para(1)}{para(2)}
          <figure class="{SCROLL}"><div><img alt="Chart 3" width="1600" src="https://cdn.example/fig3.png"></div>
          <figcaption><div><p>Figure 3. The gap during post-training RL</p><p><a href="https://cdn.example/fig3.png"
            target="_blank">View source image<span>(opens in a new window)</span></a></p></div></figcaption></figure>
          {para(3)}{para(4)}
          <figure><img src="/x.png" width="800"><figcaption>See <a href="/paper">the paper</a> for the setup.</figcaption></figure>
          {para(5)}</article></main></body></html>"""
        soup = BeautifulSoup(W.protect_content(page, URL), "html.parser")
        self.assertEqual([a.get_text() for a in soup.select("figcaption a")], ["the paper"])
        _title, content = W.extract_article(page, URL)
        text = BeautifulSoup(content, "html.parser").get_text()
        self.assertIn("Figure 3. The gap during post-training RL", text)
        self.assertNotIn("View source image", text)

    def test_lost_figures_are_counted_and_named(self):
        content = f"<div>{para(1)}{para(7)}</div>"
        lost = W.find_lost_images(tailwind_page(), content, URL)
        self.assertEqual(lost, {"total": 2, "lost": 2, "missing": ["Pipeline overview", "Measurements"]})

    def test_rescue_puts_figures_back_after_their_paragraph(self):
        content = f"<div>{para(1)}{para(2)}{para(3)}{para(4)}{para(5)}{para(6)}{para(7)}</div>"
        rescued, n = W.rescue_figures(tailwind_page(), content, URL)
        self.assertEqual(n, 2)
        soup = BeautifulSoup(rescued, "html.parser")
        first = soup.find("figure")
        self.assertIn("Paragraph 3", first.find_previous("p").get_text())
        self.assertEqual(first.img["src"], "https://openai.example/_next/image?url=https%3A%2F%2Fcdn.example%2Ffig1.png&w=3840")
        self.assertNotIn("class", first.attrs)
        self.assertEqual(W.find_lost_images(tailwind_page(), rescued, URL)["lost"], 0)

    def test_logos_cards_and_ads_are_not_figures(self):
        page = f"""<html><body><article>{para(1)}
          <div class="author-avatar"><img src="/me.png" width="400"></div>
          <a href="/other-post"><img src="/card.png" width="600"></a>
          <div class="subscribe-box"><img src="/sub.png" width="600"></div>
          <a href="/full.png"><img src="/thumb.png" width="600"></a>
          {para(2)}</article></body></html>"""
        lost = W.find_lost_images(page, f"<div>{para(1)}{para(2)}</div>", URL)
        self.assertEqual(lost["missing"], ["thumb.png"])  # linked to its own full-size file: content


class DateTests(unittest.TestCase):
    def test_to_iso_date(self):
        self.assertEqual(W.to_iso_date("2025-12-18T10:00:00Z"), "2025-12-18")
        self.assertEqual(W.to_iso_date("Published: December 18, 2025"), "2025-12-18")
        self.assertEqual(W.to_iso_date("First posted: Nov 4, 2026Last updated"), "2026-11-04")
        self.assertEqual(W.to_iso_date("2023/05/07"), "2023-05-07")
        self.assertIsNone(W.to_iso_date("2025-13-40"))
        self.assertEqual(W.format_date("2025-12-18"), "18 Dec 2025")

    def test_sources_in_order(self):
        meta = '<meta property="article:published_time" content="2024-02-01T09:00:00Z">'
        self.assertEqual(W.find_published_date(f"<html><head>{meta}</head><body><p>Published: Dec 18, 2025</p></body></html>"),
                         ("2024-02-01", "meta tag"))
        ld = '<script type="application/ld+json">{"@graph": [{"@type": "Article", "datePublished": "2026-09-13T00:49:12Z"}]}</script>'
        self.assertEqual(W.find_published_date(f"<html><head>{ld}</head><body></body></html>"),
                         ("2026-09-13", "structured data"))
        self.assertEqual(W.find_published_date(tailwind_page()), ("2025-12-18", "page text"))
        incident = "<main><p>Incident date: Aug 20, 2026</p><p>First posted: Nov 4, 2026</p></main>"
        self.assertEqual(W.find_published_date(incident)[0], "2026-11-04")
        self.assertEqual(W.find_published_date("<p>x</p>", "https://slatestarcodex.com/2014/12/07/a-story/"),
                         ("2014-12-07", "URL"))
        self.assertEqual(W.find_published_date("<p>Undated</p>", URL), (None, "none"))

    def test_title_block_has_date_line_and_dropped_note(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            page = W.clean_html("<div><p>Body only.</p></div>", "T & <b>", URL, tailwind_page(), "14pt")
        self.assertIn('<div class="date">Published 18 Dec 2025</div>', page)
        self.assertIn("<h1>T &amp; &lt;b&gt;</h1>", page)
        # Neither figure reached the body, so page 1 and stderr both say so.
        self.assertIn("2 of 2 figures were lost in extraction. Missing: Pipeline overview; Measurements.", page)
        self.assertIn(f'See the original: <a href="{URL}">', page)
        self.assertIn("2 of 2 figures lost", err.getvalue())

    def test_month_only_date_as_last_resort(self):
        page = "<article><h1>T</h1><p>A. Author * August 2026</p><p>Body.</p></article>"
        self.assertEqual(W.find_published_date(page), ("2026-08", "month in page text"))
        self.assertEqual(W.date_line("2026-08"), "Published Aug 2026")

    def test_never_today_when_no_date(self):
        self.assertEqual(W.date_line(None), "Publication date not found")


class FilenameTests(unittest.TestCase):
    def test_cut_at_a_word_never_ending_in_a_space(self):
        name = W.sanitize_filename(
            "Sidestepping Evaluation Awareness and Anticipating Misalignment with Production Evaluations")
        self.assertEqual(name, "Sidestepping Evaluation Awareness and Anticipating Misalignment with Production")
        self.assertEqual(len(W.sanitize_filename("x" * 200)), 80)


class PdfStampTests(unittest.TestCase):
    def setUp(self):
        try:
            import pypdf  # noqa: F401
        except ImportError:
            self.skipTest("pypdf not installed")

    def test_stamp_on_page_one_only(self):
        import pypdf
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "p.pdf"
            writer = pypdf.PdfWriter()
            writer.add_blank_page(width=300, height=300)
            writer.add_blank_page(width=300, height=300)
            with open(path, "wb") as f:
                writer.write(f)
            self.assertTrue(W.stamp_first_page(str(path), "Published 21 Nov 2025 · arXiv"))
            reader = pypdf.PdfReader(str(path))
            self.assertEqual(len(reader.pages), 2)
            self.assertIn("Published 21 Nov 2025 · arXiv", reader.pages[0].extract_text())


if __name__ == "__main__":
    unittest.main()
