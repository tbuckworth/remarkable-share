// Fixtures copy the shape of openai.com's article markup (Tailwind utility classes
// on <figure> and <h2>, captions outside the figure), which is what made
// Readability drop every figure and heading in Dec 2026. Synthetic text: no
// third-party pages are stored here.

import assert from "node:assert/strict";
import test from "node:test";
import { JSDOM } from "jsdom";
import { Readability } from "@mozilla/readability";

import { findLostImages, findPublishedDate, formatDate, protectContent, rescueFigures, toIsoDate, toIsoMonth } from "../src/article.js";

const URL_ = "https://openai.example/safety/post/";
const SCROLL = "scroll-mt-[calc(var(--page-top-space,var(--header-h))+var(--toc-button-h))]";
const PARA = (n) =>
  `<p>Paragraph ${n} of the article body, long enough to count as real prose for Readability's scoring of the page.</p>`;

function tailwindPage({ published = "Published: December 18, 2025" } = {}) {
  return `<!DOCTYPE html><html><head><title>Post title</title></head><body>
    <header class="site-header"><nav><a href="/">Home</a><img src="/logo.png" width="40"></nav></header>
    <main><article class="flex min-w-0 flex-col">
      <h1 class="text-h3">Post title</h1>
      <p>${published}</p>
      ${PARA(1)}${PARA(2)}
      <h2 class="text-h3 ${SCROLL}">First section</h2>
      ${PARA(3)}
      <figure class="max-w-container grid ${SCROLL}"><div><img alt="Pipeline overview" width="1600" height="900"
        src="/_next/image?url=https%3A%2F%2Fcdn.example%2Ffig1.png&amp;w=3840&amp;q=90"></div></figure>
      <div><p>Figure 1: An overview of the pipeline, with enough words to be a caption.</p></div>
      ${PARA(4)}
      <h2 class="text-h3 ${SCROLL}">Second section</h2>
      <figure class="max-w-container grid ${SCROLL}"><img alt="Measurements" width="1600" height="600"
        src="/_next/image?url=https%3A%2F%2Fcdn.example%2Ffig3.png&amp;w=3840&amp;q=90"></figure>
      <div><p>Figure 3: We display measurements across four evaluation settings in this caption.</p></div>
      ${PARA(5)}${PARA(6)}
    </article></main>
    <footer class="footer"><img src="/badge.png" width="300"></footer>
  </body></html>`;
}

function doc(html, url = URL_) {
  return new JSDOM(html, { url }).window.document;
}

function extract(html, { protect }) {
  const d = doc(html);
  if (protect) protectContent(d);
  return new Readability(d).parse();
}

test("without protection Readability drops Tailwind figures and headings (the bug)", () => {
  const out = doc(extract(tailwindPage(), { protect: false }).content);
  assert.equal(out.querySelectorAll("img").length, 0);
  assert.equal(out.querySelectorAll("h2").length, 0);
  assert.match(out.body.textContent, /Figure 3: We display/); // the caption survives alone
});

test("protectContent keeps every figure and heading", () => {
  const out = doc(extract(tailwindPage(), { protect: true }).content);
  assert.equal(out.querySelectorAll("img").length, 2);
  assert.deepEqual([...out.querySelectorAll("h2")].map((h) => h.textContent), ["First section", "Second section"]);
});

test("protectContent touches only utility tokens on content tags", () => {
  const d = doc(`<body><div class="sidebar md:flex"><figure class="wide ${SCROLL}"><img class="a [b]"></figure>
    <h2 class="${SCROLL}">x</h2><p class="lg:mt-2">y</p></div></body>`);
  assert.equal(protectContent(d), 3);
  assert.equal(d.querySelector("figure").getAttribute("class"), "wide");
  assert.equal(d.querySelector("img").getAttribute("class"), "a");
  assert.equal(d.querySelector("h2").hasAttribute("class"), false);
  assert.equal(d.querySelector("p").getAttribute("class"), "lg:mt-2"); // not a content tag
  assert.equal(d.querySelector("div").getAttribute("class"), "sidebar md:flex");
});

test("findLostImages reports the dropped figures, by alt text", () => {
  const html = tailwindPage();
  const lost = findLostImages(doc(html), extract(html, { protect: false }).content);
  assert.deepEqual(lost, { total: 2, lost: 2, missing: ["Pipeline overview", "Measurements"] });
});

test("findLostImages is quiet when the figures were kept", () => {
  const html = tailwindPage();
  assert.deepEqual(findLostImages(doc(html), extract(html, { protect: true }).content), {
    total: 2,
    lost: 0,
    missing: [],
  });
});

test("findLostImages ignores icons, avatars and images outside the article", () => {
  const html = `<!DOCTYPE html><html><body><article>
      <p>${"Opening paragraph of the piece. ".repeat(4)}</p>
      <p><img src="/avatar.png" width="32">${"Byline paragraph with an avatar. ".repeat(3)}</p>
      <p>${"Closing paragraph of the piece. ".repeat(4)}</p>
    </article><aside><img src="/related.png" width="600"></aside>
    <div><img src="/promo.png" width="800"></div></body></html>`;
  const content = `<p>${"Opening paragraph of the piece. ".repeat(4)}</p><p>${"Closing paragraph of the piece. ".repeat(4)}</p>`;
  assert.deepEqual(findLostImages(doc(html), content), { total: 0, lost: 0, missing: [] });
});

test("findLostImages matches lazy and srcset images Readability rewrote", () => {
  const html = `<!DOCTYPE html><html><body><article>
      <p>${"First paragraph text. ".repeat(5)}</p>
      <figure><img data-src="https://cdn.example/a.png" src="data:image/gif;base64,R0lGOD"></figure>
      <figure><picture><source srcset="https://cdn.example/b-640.webp 640w, https://cdn.example/b-1280.webp 1280w">
        <img src="https://cdn.example/b.png"></picture></figure>
      <p>${"Last paragraph text. ".repeat(5)}</p></article></body></html>`;
  const content = `<p>${"First paragraph text. ".repeat(5)}</p><img src="https://cdn.example/a.png">
    <img srcset="https://cdn.example/b-1280.webp 1280w"><p>${"Last paragraph text. ".repeat(5)}</p>`;
  assert.deepEqual(findLostImages(doc(html), content), { total: 2, lost: 0, missing: [] });
});

test("toIsoDate reads ISO and written-out dates, and rejects nonsense", () => {
  assert.equal(toIsoDate("2025-12-18T10:00:00Z"), "2025-12-18");
  assert.equal(toIsoDate("Published: December 18, 2025"), "2025-12-18");
  assert.equal(toIsoDate("18th Dec 2025"), "2025-12-18");
  assert.equal(toIsoDate("Sept 3, 2024"), "2024-09-03");
  assert.equal(toIsoDate("First posted: Nov 4, 2026Last updated"), "2026-11-04");
  assert.equal(toIsoDate("Thu, Jul 30, 2026, 9:14 AM"), "2026-07-30");
  assert.equal(toIsoDate("2025-13-45"), null);
  assert.equal(toIsoDate("no date here"), null);
  assert.equal(toIsoDate(""), null);
  assert.equal(formatDate("2025-12-18"), "18 Dec 2025");
});

test("published date: meta tag first", () => {
  const d = doc(`<html><head><meta property="article:published_time" content="2024-02-01T09:00:00Z">
    </head><body><article><p>Published: December 18, 2025</p></article></body></html>`);
  assert.deepEqual(findPublishedDate(d), { date: "2024-02-01", source: "meta tag" });
});

test("published date: academic and Dublin Core meta, any case", () => {
  const d = doc(`<html><head><meta name="citation_publication_date" content="2023/05/07">
    <meta name="DC.Date" content="2020-01-01"></head><body></body></html>`);
  // Google Scholar's slash form; citation_publication_date outranks DC.date.
  assert.deepEqual(findPublishedDate(d), { date: "2023-05-07", source: "meta tag" });
});

test("published date: Readability's JSON-LD date when no meta tag", () => {
  const d = doc(`<html><body><article><p>Text</p></article></body></html>`);
  assert.deepEqual(findPublishedDate(d, { readabilityTime: "2026-09-13T00:49:12.227Z" }), {
    date: "2026-09-13",
    source: "structured data",
  });
});

test("published date: 'Published' line in the text (openai.com)", () => {
  assert.deepEqual(findPublishedDate(doc(tailwindPage())), { date: "2025-12-18", source: "page text" });
});

test("published date: 'posted' wins over an incident date", () => {
  const d = doc(`<html><body><main><p>Incident date: Aug 20, 2026</p><p>Discovered: Aug 20, 2026</p>
    <p>First posted: Nov 4, 2026</p></main></body></html>`);
  assert.equal(findPublishedDate(d).date, "2026-11-04");
});

test("published date: time element, then URL", () => {
  const t = doc(`<html><body><article><time datetime="2019-06-01">June</time></article></body></html>`);
  assert.deepEqual(findPublishedDate(t), { date: "2019-06-01", source: "time element" });
  const u = doc(`<html><body><p>x</p></body></html>`);
  assert.deepEqual(findPublishedDate(u, { url: "https://slatestarcodex.com/2014/12/07/a-story-with-zombies/" }), {
    date: "2014-12-07",
    source: "URL",
  });
});

test("published date: none found is reported as none, never today", () => {
  assert.deepEqual(findPublishedDate(doc(`<html><body><p>Undated</p></body></html>`), { url: URL_ }), {
    date: null,
    source: "none",
  });
});

test("rescueFigures puts dropped figures back after the paragraph they followed", () => {
  const html = tailwindPage();
  const content = extract(html, { protect: false }).content; // figures gone
  const { content: fixed, rescued } = rescueFigures(doc(html), content);
  assert.equal(rescued, 2);
  const out = doc(fixed);
  const figs = [...out.querySelectorAll("figure")];
  assert.equal(figs.length, 2);
  // Each lands after the last surviving block before it in the source.
  assert.match(figs[0].previousElementSibling.textContent, /Paragraph 3/);
  assert.equal(
    figs[0].querySelector("img").getAttribute("src"),
    "https://openai.example/_next/image?url=https%3A%2F%2Fcdn.example%2Ffig1.png&w=3840&q=90",
  );
  assert.equal(figs[0].hasAttribute("class"), false);
  assert.deepEqual(findLostImages(doc(html), fixed), { total: 2, lost: 0, missing: [] });
});

test("rescueFigures puts a picture above its surviving caption instead of repeating it", () => {
  const html = `<!DOCTYPE html><html><body><article>
      <p>${"Opening paragraph of the piece. ".repeat(4)}</p>
      <figure class="media-column"><img src="https://cdn.example/chart.png" alt="Chart">
        <figcaption>Figure 2: The chart caption that Readability kept on its own.</figcaption></figure>
      <p>${"Closing paragraph of the piece. ".repeat(4)}</p></article></body></html>`;
  const content = `<div><p>${"Opening paragraph of the piece. ".repeat(4)}</p>
    <p>Figure 2: The chart caption that Readability kept on its own.</p>
    <p>${"Closing paragraph of the piece. ".repeat(4)}</p></div>`;
  const { content: fixed, rescued } = rescueFigures(doc(html), content);
  assert.equal(rescued, 1);
  const out = doc(fixed);
  assert.equal(out.querySelectorAll("figcaption").length, 0);
  assert.equal(out.querySelector("figure").nextElementSibling.textContent, "Figure 2: The chart caption that Readability kept on its own.");
});

test("rescueFigures leaves the article alone when nothing was lost", () => {
  const html = tailwindPage();
  const content = extract(html, { protect: true }).content;
  assert.deepEqual(rescueFigures(doc(html), content), { content, rescued: 0 });
});

test("published date: a bare month and year under the title, as a last resort", () => {
  const d = doc(`<html><body><article><h1>Training a reward seeker</h1><p>A. Author * August 2026</p>
    <p>${"Body text without dates. ".repeat(10)}</p></article></body></html>`);
  assert.deepEqual(findPublishedDate(d), { date: "2026-08", source: "month in page text" });
  assert.equal(formatDate("2026-08"), "Aug 2026");
  assert.equal(toIsoMonth("no month here 2026"), null);
});

test("protectContent drops caption links to the image file, so short captions survive", () => {
  const caption = (n, text) => `<figure class="${SCROLL}"><div><img alt="Chart ${n}" width="1600" height="900"
      src="https://cdn.example/fig${n}.png"></div>
      <figcaption><div><p>${text}</p><p><a href="https://cdn.example/fig${n}.png" target="_blank">View source image<span>(opens in a new window)</span></a></p></div></figcaption></figure>`;
  const html = `<!DOCTYPE html><html><body><main><article>
      <h1>Report</h1>${PARA(1)}${PARA(2)}
      ${caption(3, "Figure 3. The gap during post-training RL")}
      ${PARA(3)}${PARA(4)}
      <figure><img src="https://cdn.example/x.png" width="800"><figcaption>See <a href="/paper">the paper</a> for details of the setup.</figcaption></figure>
      ${PARA(5)}</article></main></body></html>`;
  const d = doc(html);
  assert.equal(protectContent(d) >= 2, true);
  assert.equal(d.querySelectorAll("figcaption a").length, 1); // the link to a page stays
  const out = doc(new Readability(d).parse().content);
  assert.match(out.body.textContent, /Figure 3\. The gap during post-training RL/);
  assert.doesNotMatch(out.body.textContent, /View source image/);
  assert.match(out.body.textContent, /the paper/);
});
