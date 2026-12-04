// Shared send pipeline, used by both the popup and the context menu.

import { toIsoDate } from "./article.js";

const NATIVE_HOST = "com.titus.web2pdf";

export function nativeMessage(msg) {
  return new Promise((resolve, reject) => {
    chrome.runtime.sendNativeMessage(NATIVE_HOST, msg, (response) => {
      if (chrome.runtime.lastError) {
        reject(new Error(chrome.runtime.lastError.message));
      } else if (response?.error) {
        reject(new Error(response.error));
      } else {
        resolve(response);
      }
    });
  });
}

export function isPdfUrl(url) {
  try {
    return new URL(url).pathname.toLowerCase().endsWith(".pdf");
  } catch {
    return false;
  }
}

export function titleFromPdfUrl(url) {
  try {
    const path = new URL(url).pathname;
    const filename = decodeURIComponent(path.split("/").pop());
    return filename.replace(/\.pdf$/i, "").replace(/[_-]+/g, " ").trim() || "untitled";
  } catch {
    return "untitled";
  }
}

/** Folder names come back bare from rmapi; the host wants a rooted path. */
export function toFolderPath(folder) {
  if (!folder || folder === "/") return "/";
  return folder.startsWith("/") ? folder : `/${folder}`;
}

/** Reading modes the popup offers; the host falls back to "auto" for anything else. */
export const MODES = ["auto", "work", "personal"];

/**
 * Local time with a numeric UTC offset, e.g. 2026-10-29T11:09:05+00:00.
 * toISOString() would give a trailing Z, which Python < 3.11 can't parse.
 */
export function isoWithOffset(date = new Date()) {
  const pad = (n) => String(Math.trunc(Math.abs(n))).padStart(2, "0");
  const offset = -date.getTimezoneOffset();
  const sign = offset >= 0 ? "+" : "-";
  return (
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}` +
    `T${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}` +
    `${sign}${pad(offset / 60)}:${pad(offset % 60)}`
  );
}

/**
 * The why-note fields every upload message carries. The host writes them into the
 * PDF's metadata (/Web2pdfNote, /Web2pdfMode, /Web2pdfUrl, /Web2pdfSentAt).
 */
export function provenance({ note = "", mode = "auto", sourceUrl = "", now = new Date() } = {}) {
  return {
    note: String(note ?? "").replace(/\s+/g, " ").trim(),
    mode: MODES.includes(mode) ? mode : "auto",
    source_url: sourceUrl || "",
    sent_at: isoWithOffset(now),
  };
}

/** The Gmail extractor supplies its own meta line; articles get one built here. */
function metaLine(article) {
  if (article.meta) return article.meta;
  const parts = [];
  if (article.byline) parts.push(article.byline);
  parts.push(article.domain);
  return parts.join(" · ");
}

/**
 * The date printed on its own line under the title: when the article was
 * published, or when the email was sent. Never the send-to-reMarkable date; the
 * host prints "Publication date not found" when this is empty.
 */
export function dateFields(article) {
  if (article.sentDate) return { published: toIsoDate(article.sentDate) || "", date_label: "Sent" };
  // findPublishedDate already gives YYYY-MM-DD or YYYY-MM; keep a month-only date as it is.
  const month = /^\d{4}-\d{2}$/.test(article.publishedTime || "") ? article.publishedTime : "";
  return { published: toIsoDate(article.publishedTime) || month, date_label: "Published" };
}

/** Figures the extraction dropped, for the note on page 1 and the popup. */
export function imageFields(article) {
  const images = article.images || {};
  return {
    images_total: Number(images.total) || 0,
    images_lost: Number(images.lost) || 0,
    images_missing: Array.isArray(images.missing) ? images.missing.slice(0, 10) : [],
  };
}

/** "Sent: <title>", plus what went wrong on the way, for the popup and the console. */
export function sentMessage(result) {
  const notes = [];
  if (result.images_lost) {
    notes.push(
      `but ${result.images_lost} of ${result.images_total} figures were dropped; page 1 links the original`,
    );
  }
  // A host warning means it uploaded without the why-note metadata or date stamp.
  if (result.warning) notes.push(result.warning);
  return notes.length ? `Sent: ${result.title} (${notes.join("; ")})` : `Sent: ${result.title}`;
}

/**
 * Extract the given tab and upload it.
 *
 * @param {chrome.tabs.Tab} tab
 * @param {string} folder rmapi folder path
 * @param {object} [opts]
 * @param {boolean} [opts.useContextTarget] target the right-clicked message
 * @param {string} [opts.note] "Why am I saving this?" — empty when there's no UI
 * @param {string} [opts.mode] one of MODES
 * @param {(msg: string) => void} [opts.onStatus]
 * @returns {Promise<{title: string, warning?: string}>}
 */
export async function sendTab(tab, folder, opts = {}) {
  const { useContextTarget = false, note = "", mode = "auto", onStatus = () => {} } = opts;
  const targetFolder = toFolderPath(folder);
  // Stamp the click, not whenever extraction finishes.
  const now = new Date();
  const stamp = (sourceUrl) => provenance({ note, mode, sourceUrl, now });

  if (isPdfUrl(tab.url)) {
    onStatus("PDF detected — uploading directly...");
    return nativeMessage({
      action: "upload_pdf",
      url: tab.url,
      title: titleFromPdfUrl(tab.url),
      folder: targetFolder,
      ...stamp(tab.url),
    });
  }

  onStatus("Extracting...");
  await chrome.scripting.executeScript({
    target: { tabId: tab.id },
    files: ["dist/content.js"],
  });

  const article = await chrome.tabs.sendMessage(tab.id, { type: "extract", useContextTarget });

  // Content script found a PDF whose URL didn't end in .pdf
  if (article?.pdf) {
    onStatus("PDF detected — uploading directly...");
    return nativeMessage({
      action: "upload_pdf",
      url: article.url,
      title: titleFromPdfUrl(article.url),
      folder: targetFolder,
      ...stamp(article.url),
    });
  }

  if (article?.error) throw new Error(`Extraction failed: ${article.error}`);
  if (!article) throw new Error("No response from page");

  onStatus("Rendering PDF and uploading...");
  const images = imageFields(article);
  const result = await nativeMessage({
    action: "upload",
    title: article.title,
    content: article.content,
    meta: metaLine(article),
    folder: targetFolder,
    ...dateFields(article),
    ...images,
    ...stamp(article.url || tab.url),
  });
  return { ...result, images_lost: images.images_lost, images_total: images.images_total };
}
