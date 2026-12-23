# -*- coding: utf-8 -*-
"""Playwright-based page inspector used by the AI browser-inspection API/CLI."""
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

_COLLECT_JS = """
() => {
  const clean = (v) => (v || '').replace(/\\s+/g, ' ').trim();
  const links = Array.from(document.querySelectorAll('a[href]')).slice(0, 1200).map((a) => ({
    text: clean(a.innerText || a.textContent).slice(0, 120),
    href: a.href || a.getAttribute('href') || '',
    title: a.getAttribute('title') || a.getAttribute('aria-label') || '',
    cls: String(a.className || '').slice(0, 120),
    hasImage: !!a.querySelector('img, amp-img'),
  })).filter((x) => x.text || x.href);
  const headings = Array.from(document.querySelectorAll('h1,h2,h3')).slice(0, 120).map((h) => ({
    tag: h.tagName.toLowerCase(), text: clean(h.innerText || h.textContent).slice(0, 160),
  })).filter((x) => x.text);
  const images = Array.from(document.querySelectorAll('img, amp-img')).slice(0, 60).map((img) => ({
    src: (img.getAttribute('src') || img.getAttribute('data-src') || '').slice(0, 300),
    alt: img.getAttribute('alt') || '',
  }));
  const classes = {};
  document.querySelectorAll('[class]').forEach((el) => {
    String(el.className).split(/\\s+/).filter(Boolean).forEach((c) => {
      if (/card|item|comic|manga|book|chapter|list|grid|cover|title|tab|nav|cate|filter/i.test(c)) {
        classes[c] = (classes[c] || 0) + 1;
      }
    });
  });
  const topClasses = Object.entries(classes).sort((a, b) => b[1] - a[1]).slice(0, 60);
  return {
    title: document.title || '',
    url: location.href,
    headings, links, images, topClasses,
    forms: document.querySelectorAll('form').length,
    textSample: clean(document.body ? document.body.innerText : '').slice(0, 3000),
  };
}
"""


def inspect_page(url: str, headless: bool = True, timeout: int = 20000,
                 wait_ms: int = 1200, wait_for: Optional[str] = None,
                 scroll: int = 0, screenshot_path: Optional[str] = None,
                 html_path: Optional[str] = None, keep_open_ms: int = 0,
                 user_agent: Optional[str] = None,
                 include_all_links: bool = False) -> Dict[str, Any]:
    """Open a URL in Chromium and return a structured page snapshot."""
    started = time.time()
    result: Dict[str, Any] = {"url": url, "headless": bool(headless), "ok": False,
                              "title": "", "final_url": url, "links": [], "headings": [],
                              "images": [], "topClasses": [], "textSample": "", "error": None}
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # pragma: no cover - optional dependency
        result["error"] = "playwright unavailable: %s" % exc
        return result
    browser = None
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=bool(headless))
            context = browser.new_context(user_agent=user_agent or DEFAULT_UA,
                                          locale="zh-CN", viewport={"width": 1366, "height": 900})
            page = context.new_page()
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=int(timeout))
            except Exception as exc:
                result["error"] = "goto failed: %s" % exc
                return result
            if wait_for:
                try:
                    page.wait_for_selector(wait_for, timeout=min(int(timeout), 8000))
                except Exception:
                    pass
            page.wait_for_timeout(max(0, int(wait_ms)))
            for index in range(max(0, int(scroll))):
                try:
                    page.evaluate("window.scrollTo(0, document.body.scrollHeight * %s / %s)" % (index + 1, max(1, int(scroll)) + 1))
                    page.wait_for_timeout(350)
                except Exception:
                    break
            html = page.content()
            if html_path:
                target = Path(html_path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(html, encoding="utf-8")
            if screenshot_path:
                target = Path(screenshot_path)
                target.parent.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(target), full_page=False, animations="disabled")
            data = page.evaluate(_COLLECT_JS) or {}
            result.update(data)
            result["final_url"] = page.url
            result["html_length"] = len(html)
            if not include_all_links:
                result["links"] = result.get("links", [])[:300]
            result["ok"] = True
            if not headless and keep_open_ms > 0:
                page.wait_for_timeout(int(keep_open_ms))
    except Exception as exc:
        result["error"] = "%s: %s" % (type(exc).__name__, exc)
    finally:
        try:
            if browser is not None:
                browser.close()
        except Exception:
            pass
    result["elapsed_ms"] = int((time.time() - started) * 1000)
    return result
