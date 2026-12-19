"""Single source of truth for Gemini Web DOM selectors, text normalization, and page JS."""

from __future__ import annotations

import re
import unicodedata
from typing import Any

# Ordered fallback selectors (verified against live gemini.google.com/app?hl=en and Arabic RTL UI).
SELECTORS: dict[str, list[str]] = {
    "editor": [
        'div.ql-editor[role="textbox"][contenteditable="true"]',
        'div.ql-editor[role="textbox"]',
        'rich-textarea [contenteditable="true"]',
    ],
    "mode_picker_btn": [
        'button[data-test-id="bard-mode-menu-button"]',
        "bard-mode-switcher button",
        'button[aria-label*="mode picker" i]',
    ],
    "mode_menu_items": [
        'gem-menu-item[role="menuitemradio"]',
        '[role="menuitemradio"]',
    ],
    "upload_trigger_btn": [
        'button[aria-label="Upload & tools"]',
        'button:has(mat-icon[fonticon="plus"])',
        'button:has(mat-icon[fonticon="add"])',
        'button[aria-label*="Upload" i]',
        'button[aria-label*="تحميل"]',
    ],
    "upload_files_item": [
        '[role="menuitem"][aria-label*="Upload files" i]:visible',
        '[role="menuitem"]:has(mat-icon[fonticon="attach_file"]):visible',
        '[role="menuitem"]:has-text("Upload files"):visible',
        '[role="menuitem"]:has-text("تحميل ملفات"):visible',
        'button[data-test-id="local-images-files-uploader-button"]:visible',
    ],
    "send_btn": [
        "button.send-button",
        'button:has(mat-icon[fonticon="send"])',
        'button[aria-label*="Send" i]',
        'button[aria-label*="إرسال"]',
    ],
    "stop_btn": [
        'button[aria-label*="Stop" i]',
        'button[aria-label*="إيقاف"]',
        "button.stop-button",
        'button:has(mat-icon[fonticon="stop"])',
        'button:has(mat-icon[fonticon="stop_circle"])',
    ],
    "response_copy_btn": [
        "copy-button button",
        'button[data-test-id="copy-button"]',
        'button[aria-label="Copy"]',
        'button[aria-label*="Copy response" i]',
        'button[aria-label*="نسخ"]',
        'button:has(mat-icon[fonticon="content_copy"])',
    ],
    "attachment_chips": [
        "mat-basic-chip:has(.gem-attachment-text)",
        ".gem-attachment-text",
        "uploader-file-preview",
    ],
    "attachment_remove_btn": [
        "mat-basic-chip:has(.gem-attachment-text) button",
        'button[aria-label^="close " i]',
        'button[aria-label*="Remove file" i]',
    ],
    "upload_toast": [
        ".mat-mdc-snack-bar-label",
        "simple-snack-bar",
        '[role="alert"]',
    ],
}

# Canonical model aliases -> ordered match tokens (Latin first, then Arabic without harakat).
MODEL_ALIASES: dict[str, tuple[str, ...]] = {
    "neon": ("4 neon", "gemini-neon", "neon", "deeper analysis", "تحليل اعمق", "تحليل أعمق"),
    "gemini-4-neon": ("4 neon", "gemini-neon", "neon", "deeper analysis", "تحليل اعمق", "تحليل أعمق"),
    "gemini-neon": ("4 neon", "gemini-neon", "neon", "deeper analysis", "تحليل اعمق", "تحليل أعمق"),
    "pro": ("4 neon", "gemini-neon", "neon", "pro", "deeper analysis", "تحليل اعمق", "تحليل أعمق"),
    "thinking": ("4 neon", "gemini-neon", "neon", "thinking", "deeper analysis", "تحليل اعمق", "تحليل أعمق"),
    "hydrogen": ("4 hydrogen", "4-hydrogen", "hydrogen", "everyday help", "مساعدة يومية"),
    "gemini-4-hydrogen": ("4 hydrogen", "4-hydrogen", "hydrogen", "everyday help", "مساعدة يومية"),
    "fast": ("4 hydrogen", "4-hydrogen", "hydrogen", "fast", "everyday help", "مساعدة يومية"),
    "flash": ("4 hydrogen", "4-hydrogen", "hydrogen", "flash", "everyday help", "مساعدة يومية"),
    "auto": ("auto", "adapts to your needs", "المتكيف"),
    "default": ("auto", "adapts to your needs", "المتكيف"),
}

# Canonical thinking level aliases -> ordered match tokens.
THINKING_ALIASES: dict[str, tuple[str, ...]] = {
    "low": ("low", "fast and efficient", "منخفض"),
    "medium": ("medium", "balanced depth", "متوسط"),
    "high": ("high", "extra thorough", "عال", "مرتفع"),
}

CHAT_URL_RE = re.compile(r"^https://gemini\.google\.com/(u/\d+/)?app/[A-Za-z0-9_-]{8,}$")


def normalize_ui_text(text: str) -> str:
    """Normalize UI text: NFKC, strip Unicode combining marks (Arabic harakat), collapse spaces, lowercase."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    # Normalize alef variants for Arabic robustness
    stripped = stripped.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
    return re.sub(r"\s+", " ", stripped).strip().lower()


def is_valid_chat_url(url: str | None) -> bool:
    if not url or not isinstance(url, str):
        return False
    base = url.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    return bool(CHAT_URL_RE.match(base))


def strip_url_query(url: str) -> str:
    return url.split("?", 1)[0].split("#", 1)[0]


def extract_chat_id(url: str) -> str | None:
    base = strip_url_query(url).rstrip("/")
    if not CHAT_URL_RE.match(base):
        return None
    return base.rsplit("/", 1)[-1]


def match_model_tokens(requested: str | None) -> tuple[str, ...]:
    key = normalize_ui_text(requested or "neon")
    if key in MODEL_ALIASES:
        return MODEL_ALIASES[key]
    for alias, tokens in MODEL_ALIASES.items():
        if alias in key:
            return tokens
    return (key,) if key else MODEL_ALIASES["neon"]


def match_thinking_tokens(level: str | None) -> tuple[str, ...] | None:
    if not level:
        return None
    key = normalize_ui_text(level)
    return THINKING_ALIASES.get(key)


# Injected via context.add_init_script() BEFORE any page loads:
# 1. Intercepts navigator.clipboard.writeText / write AND DataTransfer.prototype.setData
#    so clicking Gemini's Copy button captures exact Markdown WITHOUT touching Windows OS clipboard.
# 2. Exposes window.__gwm with a MutationObserver quiet-time tracker + DOM-to-Markdown fallback.
INIT_SCRIPT = r"""
(() => {
  if (window.__gwmInstalled) return;
  window.__gwmInstalled = true;

  // --- 1. Clipboard intercept (never touches OS clipboard) ---
  window.__gwmCopied = null;
  window.__gwmCopiedAt = 0;

  const stash = (t) => {
    if (t === null || t === undefined) return;
    window.__gwmCopied = String(t);
    window.__gwmCopiedAt = Date.now();
  };

  try {
    if (typeof Clipboard !== "undefined" && Clipboard.prototype) {
      Clipboard.prototype.writeText = async function (t) {
        stash(t);
      };
      Clipboard.prototype.write = async function (items) {
        try {
          for (const it of items || []) {
            if (it && Array.isArray(it.types) && it.types.includes("text/plain")) {
              const blob = await it.getType("text/plain");
              stash(await blob.text());
              return;
            }
          }
        } catch (_) {}
      };
    }
  } catch (_) {}

  try {
    const origSetData = DataTransfer.prototype.setData;
    DataTransfer.prototype.setData = function (type, val) {
      if (type === "text/plain") stash(val);
      return origSetData.call(this, type, val);
    };
  } catch (_) {}

  // --- 2. MutationObserver quiet-time & state helper ---
  let lastMut = Date.now();
  let obsAttached = false;

  const attachObs = () => {
    if (obsAttached || !document.body) return;
    obsAttached = true;
    const obs = new MutationObserver(() => {
      lastMut = Date.now();
    });
    obs.observe(document.body, { childList: true, subtree: true, characterData: true });
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", attachObs, { once: true });
  } else {
    attachObs();
  }

  const isVisible = (el) => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));

  window.__gwm = {
    state() {
      attachObs();
      const queries = document.querySelectorAll("user-query").length;
      const resps = document.querySelectorAll("model-response");
      const last = resps[resps.length - 1] || null;
      const stopBtn = document.querySelector(
        'button[aria-label*="Stop" i], button[aria-label*="إيقاف"], button.stop-button, button:has(mat-icon[fonticon="stop"]), button:has(mat-icon[fonticon="stop_circle"])'
      );
      const copyBtn = last
        ? last.querySelector(
            'copy-button button, button[data-test-id="copy-button"], button[aria-label="Copy"], button[aria-label*="Copy response" i], button[aria-label*="نسخ"], button:has(mat-icon[fonticon="content_copy"])'
          )
        : null;
      const msgContent = last ? last.querySelector("message-content") : null;
      const rawText = msgContent ? (msgContent.innerText || "").trim() : "";
      const errBanner = document.querySelector(
        'snack-bar-container, [role="alert"], .error-message, .response-error'
      );
      const errText = errBanner && isVisible(errBanner) ? (errBanner.innerText || "").trim().slice(0, 300) : null;
      const canvas = !!document.querySelector("immersive-panel, code-immersive-panel");
      const attachments = document.querySelectorAll("mat-basic-chip .gem-attachment-text, uploader-file-preview").length;
      return {
        url: location.href,
        attachments,
        queries,
        responses: resps.length,
        generating: isVisible(stopBtn),
        hasActions: !!copyBtn,
        lastLen: rawText.length,
        quietMs: Date.now() - lastMut,
        error: errText || null,
        canvas,
      };
    },

    domToMarkdown() {
      const resps = document.querySelectorAll("model-response");
      const last = resps[resps.length - 1];
      if (!last) return "";
      const mc = last.querySelector("message-content") || last;
      const clone = mc.cloneNode(true);
      clone
        .querySelectorAll(
          'model-thoughts, [class*="thought"], sources-list, source-footnote, .citation, message-actions, button'
        )
        .forEach((n) => n.remove());

      const walk = (node) => {
        if (!node) return "";
        if (node.nodeType === Node.TEXT_NODE) return node.nodeValue || "";
        if (node.nodeType !== Node.ELEMENT_NODE) return "";
        const tag = node.tagName.toLowerCase();

        if (tag === "code-block" || tag === "pre") {
          const codeEl = node.querySelector("code") || node;
          let lang = "";
          const header = node.querySelector(".code-block-decoration span, .header-text, [class*='language']");
          if (header && header.textContent) {
            const h = header.textContent.trim().toLowerCase();
            if (h && h !== "code snippet" && !h.includes("copy")) lang = h;
          }
          if (!lang) {
            const cls = (codeEl.className || "").toString();
            const m = cls.match(/language-([A-Za-z0-9_+-]+)/);
            if (m) lang = m[1];
          }
          const codeText = (codeEl.innerText || codeEl.textContent || "").replace(/\r\n/g, "\n");
          return `\n\`\`\`${lang}\n${codeText.trimEnd()}\n\`\`\`\n\n`;
        }
        if (tag === "code") {
          return "`" + (node.textContent || "") + "`";
        }
        if (tag === "br") return "\n";
        const children = Array.from(node.childNodes).map(walk).join("");
        if (/^h[1-6]$/.test(tag)) {
          const lvl = parseInt(tag[1], 10);
          return `\n${"#".repeat(lvl)} ${children.trim()}\n\n`;
        }
        if (tag === "p") return `${children.trim()}\n\n`;
        if (tag === "li") return `- ${children.trim()}\n`;
        if (tag === "strong" || tag === "b") return `**${children}**`;
        if (tag === "em" || tag === "i") return `*${children}*`;
        if (tag === "a") {
          const href = node.getAttribute("href") || "";
          return href ? `[${children.trim()}](${href})` : children;
        }
        return children;
      };

      return walk(clone).replace(/\n{3,}/g, "\n\n").trim();
    },

    cleanInnerTextLen() {
      const resps = document.querySelectorAll("model-response");
      const last = resps[resps.length - 1];
      if (!last) return 0;
      const mc = last.querySelector("message-content") || last;
      const clone = mc.cloneNode(true);
      clone
        .querySelectorAll('model-thoughts, [class*="thought"], message-actions, button')
        .forEach((n) => n.remove());
      return (clone.innerText || "").trim().length;
    },
  };
})();
"""
