// What the content script does around Readability: keep figures it would wrongly
// delete, find the publication date, and count the figures it dropped anyway.
// Plain DOM code, so the tests run it under jsdom.

// --- Keep figures and headings -------------------------------------------------
// Before scoring, Readability deletes any element whose class or id matches its
// "unlikely candidate" words (header, footer, menu, sidebar, comment, ...). Sites
// built with Tailwind carry utility classes such as
// scroll-mt-[calc(var(--header-h)+1rem)] on every figure and heading, so all of
// them went (openai.com, 2026-12). Tokens holding [ ] ( ) : @ or / are utility
// classes with values or variants, never meaningful names, so dropping them from
// content tags is safe. Only content tags: trimming every element let Readability
// drop real text elsewhere (alignment.openai.com).
//
// Links inside a caption to the image file itself ("View source image (opens in a
// new window)" on alignment.openai.com) go too. Readability counts their text as
// link density and dropped short captions for it; in print they are noise anyway.

const CONTENT_TAGS = "figure, picture, img, figcaption, h1, h2, h3, h4, h5, h6";
const UTILITY_TOKEN = /[[\]():@/]/;

/**
 * Remove utility-class tokens from content tags, and caption links to image files,
 * in doc (a clone). Returns how many elements changed.
 */
export function protectContent(doc) {
  let changed = 0;
  for (const a of doc.querySelectorAll("figcaption a[href]")) {
    let path = "";
    try {
      path = new URL(a.getAttribute("href"), doc.baseURI).pathname;
    } catch {
      continue;
    }
    if (!IMAGE_FILE.test(path)) continue;
    const parent = a.parentElement;
    a.remove();
    // Drop the paragraph it sat in when nothing else is left there.
    if (parent && parent.tagName !== "FIGCAPTION" && !parent.textContent.trim() && !parent.querySelector("img")) parent.remove();
    changed++;
  }
  for (const el of doc.querySelectorAll(CONTENT_TAGS)) {
    const cls = el.getAttribute("class");
    if (!cls) continue;
    const tokens = cls.split(/\s+/).filter(Boolean);
    const keep = tokens.filter((t) => !UTILITY_TOKEN.test(t));
    if (keep.length !== tokens.length) {
      if (keep.length) el.setAttribute("class", keep.join(" "));
      else el.removeAttribute("class");
      changed++;
    }
  }
  return changed;
}

// --- Publication date ----------------------------------------------------------

const MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"];
const MONTH = "(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\\.?";
const DAY = "(\\d{1,2})(?:st|nd|rd|th)?";
// "December 18, 2025", "Dec 18 2025", "18 December 2025", "18th Dec, 2025".
// The year may run straight into the next word ("2026Last updated"), hence (?!\d).
const TEXT_DATE = new RegExp(
  `\\b(?:${MONTH}\\s+${DAY},?\\s+(\\d{4})|${DAY}\\s+${MONTH},?\\s+(\\d{4}))(?!\\d)`,
  "i",
);
// 2025-12-18, and the 2025/12/18 that citation_publication_date uses.
const ISO_DATE = /\b(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?!\d)/;

function validDate(y, m, d) {
  const [Y, M, D] = [Number(y), Number(m), Number(d)];
  if (!(Y >= 1900 && Y <= 2100 && M >= 1 && M <= 12 && D >= 1 && D <= 31)) return null;
  return `${Y}-${String(M).padStart(2, "0")}-${String(D).padStart(2, "0")}`;
}

/** The first date in value as YYYY-MM-DD: ISO forms and written-out English forms. */
export function toIsoDate(value) {
  if (!value) return null;
  const s = String(value);
  const iso = s.match(ISO_DATE);
  if (iso) return validDate(iso[1], iso[2], iso[3]);
  const t = s.match(TEXT_DATE);
  if (!t) return null;
  const [mon, day, year] = t[1] ? [t[1], t[2], t[3]] : [t[5], t[4], t[6]];
  return validDate(year, MONTHS.indexOf(mon.toLowerCase().slice(0, 3)) + 1, day);
}

/** "2025-12-18" -> "18 Dec 2025"; a month alone, "2026-08" -> "Aug 2026". */
export function formatDate(iso) {
  const m = /^(\d{4})-(\d{2})(?:-(\d{2}))?$/.exec(iso || "");
  if (!m) return "";
  const month = MONTHS[Number(m[2]) - 1];
  if (!month) return "";
  const name = `${month[0].toUpperCase()}${month.slice(1)} ${m[1]}`;
  return m[3] ? `${Number(m[3])} ${name}` : name;
}

// "August 2026" with no day, as alignment.anthropic.com writes it under the title.
const MONTH_YEAR = new RegExp(`\\b${MONTH}\\s+((?:19|20)\\d{2})(?!\\d)`, "i");

/** A month and year with no day, as YYYY-MM. */
export function toIsoMonth(value) {
  const m = String(value || "").match(MONTH_YEAR);
  if (!m) return null;
  return `${m[2]}-${String(MONTHS.indexOf(m[1].toLowerCase().slice(0, 3)) + 1).padStart(2, "0")}`;
}

// Lower-cased meta names and properties, best first.
const DATE_META = [
  "article:published_time", "og:article:published_time", "og:published_time", "datepublished",
  "citation_publication_date", "citation_online_date", "citation_date", "dc.date.issued",
  "dcterms.issued", "dc.date", "dcterms.date", "parsely-pub-date", "sailthru.date", "pubdate",
  "publish-date", "publish_date", "date",
];

function metaDate(doc) {
  const found = new Map();
  for (const el of doc.querySelectorAll("meta[content]")) {
    for (const key of ["property", "name", "itemprop"]) {
      const k = (el.getAttribute(key) || "").toLowerCase();
      if (k && !found.has(k)) found.set(k, el.getAttribute("content"));
    }
  }
  for (const k of DATE_META) {
    const d = toIsoDate(found.get(k));
    if (d) return d;
  }
  return null;
}

/** Visible-ish text of el: textContent without <script>, <style>, <noscript> or <template>. */
function readableText(el, limit) {
  if (!el) return "";
  const walker = el.ownerDocument.createTreeWalker(el, 4 /* NodeFilter.SHOW_TEXT */);
  const skip = /^(SCRIPT|STYLE|NOSCRIPT|TEMPLATE)$/;
  let out = "";
  for (let n = walker.nextNode(); n && out.length < limit; n = walker.nextNode()) {
    if (!skip.test(n.parentNode?.nodeName || "")) out += `${n.nodeValue} `;
  }
  return out.slice(0, limit);
}

function contentRoot(doc) {
  return doc.querySelector("article") || doc.querySelector("main") || doc.body;
}

/**
 * When the page says it was published, as {date: "YYYY-MM-DD" (or "YYYY-MM") | null, source}.
 * Never the send date: when nothing is found the caller prints that it wasn't.
 */
export function findPublishedDate(doc, { readabilityTime = "", url = "" } = {}) {
  const root = contentRoot(doc);
  const tries = [
    ["meta tag", () => metaDate(doc)],
    // Readability reads datePublished from the page's JSON-LD.
    ["structured data", () => toIsoDate(readabilityTime)],
    ["datePublished element", () => {
      const el = doc.querySelector('[itemprop="datePublished"], time[pubdate]');
      return el && toIsoDate(el.getAttribute("datetime") || el.getAttribute("content") || el.textContent);
    }],
    // "Published: December 18, 2025", "First posted: Nov 4, 2026" near the top.
    // Not "date:" or "updated:", which pick up incident and edit dates.
    ["page text", () => {
      const head = readableText(root, 5000);
      const m = head.match(/(?:published|posted)(?:\s+on)?\s*[:\s]\s*[^\n]{0,40}/i);
      return m && toIsoDate(m[0]);
    }],
    ["time element", () => {
      const el = root?.querySelector("time[datetime]") || doc.querySelector("time[datetime]");
      return el && toIsoDate(el.getAttribute("datetime"));
    }],
    ["URL", () => {
      const m = String(url).match(/\/((?:19|20)\d{2})\/(\d{1,2})\/(\d{1,2})(?:\/|$)/);
      return m && validDate(m[1], m[2], m[3]);
    }],
    // Last: a bare "August 2026" right under the title. Month precision only.
    ["month in page text", () => toIsoMonth(normText(readableText(root, 3000)).slice(0, 600))],
  ];
  for (const [source, find] of tries) {
    let date = null;
    try {
      date = find();
    } catch {
      date = null;
    }
    if (date) return { date, source };
  }
  return { date: null, source: "none" };
}

// --- Figures Readability dropped anyway ---------------------------------------
// Readability drops figures for more reasons than class names: on anthropic.com a
// figure sits in a "media-column" div, which its class weighting scores as page
// furniture; Medium loses most captioned photos to its image-to-text ratio rules.
// So after extraction: find the content images between the first and last
// paragraph Readability kept, put back every lost <figure> after the paragraph it
// followed, and count what is still missing so the gap is never silent.

const MIN_FIGURE_PX = 150;
const URL_ATTRS = ["src", "srcset", "data-src", "data-srcset", "data-original", "data-lazy-src"];
// Blocks that hold pictures but not the article's: logos, cards for other posts,
// sign-up boxes, paywalls, comments.
const NOT_CONTENT = /logo|related|featured|promo|subscri|newsletter|advert|sponsor|banner|barrier|paywall|comment|avatar/i;
const IMAGE_FILE = /\.(png|jpe?g|gif|webp|avif|svg)(\?|#|$)/i;

function urlKeys(el, base) {
  const keys = new Set();
  const add = (raw) => {
    if (!raw || raw.startsWith("data:")) return;
    let u;
    try {
      u = new URL(raw, base);
    } catch {
      return;
    }
    u.hash = "";
    keys.add(u.href);
    // Image proxies (Next.js /_next/image?url=...) wrap the real file.
    const inner = u.searchParams.get("url");
    if (inner) add(inner);
  };
  const nodes = [el, ...(el.closest("picture")?.querySelectorAll("source") || [])];
  for (const node of nodes) {
    for (const attr of URL_ATTRS) {
      const v = node.getAttribute(attr);
      if (!v) continue;
      if (attr.includes("srcset")) v.split(",").forEach((part) => add(part.trim().split(/\s+/)[0]));
      else add(v);
    }
  }
  return keys;
}

function normText(s) {
  return (s || "").replace(/\s+/g, " ").trim();
}

function classChain(el, stop) {
  const parts = [];
  for (let n = el; n && n !== stop; n = n.parentElement) {
    parts.push(typeof n.className === "string" ? n.className : "", n.id || "");
  }
  return parts.join(" ");
}

function isContentSized(img) {
  if (img.closest("figure")) return true;
  const rect = img.getBoundingClientRect?.();
  const width = Math.max(rect?.width || 0, img.naturalWidth || 0, Number(img.getAttribute("width")) || 0);
  return width >= MIN_FIGURE_PX;
}

/** A link around the image that goes to another page (a card, an ad), not to the image itself. */
function linksAway(img, base) {
  const href = img.closest("a[href]")?.getAttribute("href");
  if (!href || href.startsWith("#")) return false;
  try {
    return !IMAGE_FILE.test(new URL(href, base).pathname);
  } catch {
    return false;
  }
}

const BLOCKS = "p, li, h1, h2, h3, h4, h5, h6, blockquote, pre";
const FOLLOWS = 4; // Node.DOCUMENT_POSITION_FOLLOWING

function follows(a, b) {
  // true when b comes after a in document order
  return Boolean(a.compareDocumentPosition(b) & FOLLOWS);
}

/** Source elements holding the first and last substantial paragraph of the extracted article. */
function articleSpan(sourceDoc, extracted) {
  const paras = [...extracted.querySelectorAll("p, li")]
    .map((p) => normText(p.textContent))
    .filter((t) => t.length >= 40);
  if (!paras.length) return null;
  const sourceParas = [...sourceDoc.querySelectorAll("p, li")];
  const matches = (p, text) => normText(p.textContent).startsWith(text.slice(0, 60));
  const first = sourceParas.find((p) => matches(p, paras[0]));
  if (!first) return null;
  // The first match after `first`: comments quoting the ending come later.
  const last = sourceParas.find((p) => (p === first || follows(first, p)) && matches(p, paras[paras.length - 1]));
  if (!last) return null;
  let root = first.parentElement;
  while (root && !root.contains(last)) root = root.parentElement;
  return { first, last, root: root || sourceDoc.body };
}

function within(node, span) {
  const afterFirst = span.first.contains(node) || follows(span.first, node);
  const beforeLast = span.last.contains(node) || follows(node, span.last);
  return afterFirst && beforeLast;
}

/** Content images of the source: [{img, keys}], one per distinct picture, in document order. */
function contentImages(sourceDoc, extracted) {
  const base = sourceDoc.baseURI;
  const span = articleSpan(sourceDoc, extracted);
  const root = span ? span.root : contentRoot(sourceDoc);
  const seen = new Set();
  const found = [];
  for (const img of root.querySelectorAll("img")) {
    if (img.closest("nav, header, footer, aside, noscript")) continue;
    if (span && !within(img, span)) continue;
    if (!isContentSized(img) || linksAway(img, base) || NOT_CONTENT.test(classChain(img, root))) continue;
    const keys = urlKeys(img, base);
    if (!keys.size || [...keys].some((k) => seen.has(k))) continue;
    keys.forEach((k) => seen.add(k));
    found.push({ img, keys });
  }
  return found;
}

function keptKeys(extracted, base) {
  const kept = new Set();
  for (const img of extracted.querySelectorAll("img")) urlKeys(img, base).forEach((k) => kept.add(k));
  return kept;
}

function parseInto(sourceDoc, html) {
  const d = sourceDoc.implementation.createHTMLDocument("");
  d.body.innerHTML = html || "";
  return d;
}

/**
 * Content images of sourceDoc that are missing from the extracted HTML.
 * Returns {total, lost, missing: [alt text or file name of each lost image]}.
 */
export function findLostImages(sourceDoc, articleHtml) {
  const extracted = parseInto(sourceDoc, articleHtml);
  const kept = keptKeys(extracted, sourceDoc.baseURI);
  const images = contentImages(sourceDoc, extracted);
  const missing = images
    .filter(({ keys }) => ![...keys].some((k) => kept.has(k)))
    .map(({ img, keys }) => normText(img.getAttribute("alt") || [...keys][0].split("/").pop().split("?")[0]).slice(0, 80));
  return { total: images.length, lost: missing.length, missing };
}

const KEEP_ATTRS = {
  IMG: ["src", "srcset", "alt", "width", "height"],
  SOURCE: ["srcset", "type", "media"],
  A: ["href"],
};

/** A copy of a source <figure> fit for the printed article: picture and caption, no page machinery. */
function cleanFigure(figure, outDoc, base) {
  const fig = outDoc.importNode(figure, true);
  fig.querySelectorAll("script, style, noscript, button, iframe, template").forEach((n) => n.remove());
  if (fig.querySelector("img")) fig.querySelectorAll("svg").forEach((n) => n.remove());
  for (const el of [fig, ...fig.querySelectorAll("*")]) {
    if (el.tagName === "IMG") {
      // Lazy loaders keep the real file in data-*; the printer runs no scripts.
      const src = el.getAttribute("src") || "";
      if ((!src || src.startsWith("data:")) && el.getAttribute("data-src")) el.setAttribute("src", el.getAttribute("data-src"));
      if (!el.getAttribute("srcset") && el.getAttribute("data-srcset")) el.setAttribute("srcset", el.getAttribute("data-srcset"));
    }
    const keep = KEEP_ATTRS[el.tagName] || [];
    for (const { name } of [...el.attributes]) if (!keep.includes(name)) el.removeAttribute(name);
    for (const attr of ["src", "href"]) {
      const v = el.getAttribute(attr);
      if (v && !v.startsWith("data:")) {
        try {
          el.setAttribute(attr, new URL(v, base).href);
        } catch {
          el.removeAttribute(attr);
        }
      }
    }
    const srcset = el.getAttribute("srcset");
    if (srcset) {
      el.setAttribute("srcset", srcset.split(",").map((part) => {
        const [u, ...rest] = part.trim().split(/\s+/);
        try {
          return [new URL(u, base).href, ...rest].join(" ");
        } catch {
          return "";
        }
      }).filter(Boolean).join(", "));
    }
  }
  return fig;
}

/**
 * Put back the <figure>s Readability dropped, each after the last paragraph before
 * it that survived. Returns {content: html, rescued: count}.
 */
export function rescueFigures(sourceDoc, articleHtml) {
  const base = sourceDoc.baseURI;
  const out = parseInto(sourceDoc, articleHtml);
  const kept = keptKeys(out, base);
  const lostFigures = [];
  for (const { img, keys } of contentImages(sourceDoc, out)) {
    const figure = img.closest("figure");
    if (!figure || [...keys].some((k) => kept.has(k)) || lostFigures.includes(figure)) continue;
    lostFigures.push(figure);
  }
  if (!lostFigures.length) return { content: articleHtml, rescued: 0 };

  // Output blocks by the start of their text, to find where each figure belongs.
  const outBlocks = new Map();
  for (const el of out.body.querySelectorAll(BLOCKS)) {
    const t = normText(el.textContent).slice(0, 60);
    if (t.length >= 15 && !outBlocks.has(t)) outBlocks.set(t, el);
  }
  const sourceBlocks = [...sourceDoc.querySelectorAll(BLOCKS)];
  const lastPlaced = new Map();
  let rescued = 0;
  const captions = [...out.body.querySelectorAll("figcaption, p")];
  for (const figure of lostFigures) {
    // A caption Readability kept on its own: put the picture just above it.
    const caption = normText(figure.querySelector("figcaption")?.textContent).slice(0, 60);
    const keptCaption = caption.length >= 15 && captions.find((c) => normText(c.textContent).startsWith(caption));
    if (keptCaption) {
      const fig = cleanFigure(figure, out, base);
      fig.querySelector("figcaption")?.remove();
      keptCaption.before(fig);
      rescued++;
      continue;
    }
    let anchor = null;
    for (let i = sourceBlocks.length - 1; i >= 0 && !anchor; i--) {
      const block = sourceBlocks[i];
      if (figure.contains(block) || !follows(block, figure)) continue;
      anchor = outBlocks.get(normText(block.textContent).slice(0, 60)) || null;
    }
    if (!anchor) continue;
    const target = anchor.closest("ul, ol, blockquote, table") || anchor;
    const after = lastPlaced.get(target) || target;
    const fig = cleanFigure(figure, out, base);
    after.after(fig);
    lastPlaced.set(target, fig);
    rescued++;
  }
  return { content: rescued ? out.body.innerHTML : articleHtml, rescued };
}
