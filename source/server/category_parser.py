# -*- coding: utf-8 -*-
"""Generic category/list-page card parser used by SitePlugin.get_category_feed."""
import re
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin, urlparse

from lxml import html as lxml_html

_NAV_TEXTS = {
    "首页", "首頁", "分类", "分類", "全部", "排行", "排行榜", "更多", "更多分类", "更多分類",
    "开始阅读", "開始閱讀", "继续阅读", "繼續閱讀", "从头开始阅读", "我的书架", "我的書架",
    "登录", "註冊", "注册", "搜索", "最新更新", "最近更新", "人气推荐", "熱門", "热门",
    "返回", "上一页", "下一页", "尾页", "末页",
}
_GENERIC_CHAPTER_RE = re.compile(r"^(?:第\s*)?\d+(?:\.\d+)?\s*[话話章回节節集卷部]?$")
_BAD_COVER_RE = re.compile(r"(default_cover|blank\.gif|placeholder|loading|spacer|pixel|data:image)", re.I)
_LOGO_BASENAME_RE = re.compile(r"^(?:s?logo|site[-_]?logo|default_cover|blank|placeholder|loading|spacer|pixel)(?:[._-]|$)", re.I)
_ALT_SUFFIX_RE = re.compile(r"\s*(?:漫画封面|漫畫封面|漫画图片|封面图|封面)$")


def _bad_cover(value: str) -> bool:
    if not value:
        return True
    if _BAD_COVER_RE.search(value):
        return True
    name = value.split("?", 1)[0].rstrip("/").split("/")[-1]
    return bool(_LOGO_BASENAME_RE.match(name))


def _text(node: Any) -> str:
    if node is None:
        return ""
    if isinstance(node, str):
        return " ".join(node.split())
    try:
        return " ".join(str(node.text_content() or "").split())
    except Exception:
        return " ".join(str(node).split())


def best_title(*candidates: Any) -> str:
    for value in candidates:
        text = _text(value)
        if not text:
            continue
        text = _ALT_SUFFIX_RE.sub("", text).strip()
        if not text or text in _NAV_TEXTS:
            continue
        if "Created with Sketch" in text or len(text) > 120:
            continue
        if _GENERIC_CHAPTER_RE.fullmatch(text) or re.fullmatch(r"[\d\s./-]+", text):
            continue
        return text
    return ""


def _attr(node: Any, xpath: str) -> str:
    if not xpath:
        return ""
    try:
        values = node.xpath(xpath)
    except Exception:
        return ""
    if not values:
        return ""
    first = values[0]
    return _text(first)


def _cover_from_node(node: Any, base_url: str, config: Dict[str, Any]) -> str:
    cover_xpath = config.get("cover_xpath")
    candidates = []
    if cover_xpath:
        try:
            candidates.extend(node.xpath(cover_xpath))
        except Exception:
            pass

    def extract_from_attrs(element: Any) -> List[str]:
        values = []
        for attr in ("data-src", "data-original", "data-lazy-src", "data-bg", "data-cover",
                     "data-image", "data-url", "srcset", "src"):
            value = element.get(attr, "") if hasattr(element, "get") else ""
            if attr == "srcset" and value:
                value = value.split(",")[0].strip().split(" ")[0]
            if value:
                values.append(value)
        style = element.get("style", "") if hasattr(element, "get") else ""
        for match in re.finditer(r"url\(['\"]?([^)'\"]+)", style or ""):
            value = match.group(1).strip()
            if value and not value.lower().startswith("data:"):
                values.insert(0, value)
        return values

    # The card anchor itself may be lazy-loaded via data-original / background-image.
    direct_values = extract_from_attrs(node)
    try:
        candidates.extend(node.xpath(".//*[@data-src or @data-original or @data-lazy-src or @data-bg or @data-cover or @data-image or @role='img' or contains(@class,'lazy') or contains(@style,'url(')]"))
    except Exception:
        pass
    try:
        candidates.extend(node.xpath(".//img | .//amp-img | self::img | self::amp-img"))
    except Exception:
        pass
    for image in candidates:
        if isinstance(image, str):
            values = [image]
        else:
            values = extract_from_attrs(image)
        for value in values:
            value = (value or "").strip()
            if not value or _bad_cover(value):
                continue
            absolute = urljoin(base_url, value)
            if urlparse(absolute).scheme in ("http", "https"):
                return absolute
    for value in direct_values:
        if not value or _bad_cover(value):
            continue
        absolute = urljoin(base_url, value)
        if urlparse(absolute).scheme in ("http", "https"):
            return absolute
    return ""


def parse_category_cards(content: Any, base_url: str, config: Optional[Dict[str, Any]] = None) -> List[Dict[str, str]]:
    """Extract unique comic cards from a category/list page using generic anchor heuristics."""
    config = config or {}
    if isinstance(content, bytes):
        content = content.decode("utf-8", errors="replace")
    try:
        document = lxml_html.fromstring(str(content or "<html></html>"))
    except Exception:
        return []
    card_xpath = config.get("card_xpath")
    if card_xpath:
        try:
            nodes = document.xpath(card_xpath)
        except Exception:
            nodes = []
    else:
        nodes = document.xpath("//a[@href]")
    link_contains = config.get("link_contains") or []
    if isinstance(link_contains, str):
        link_contains = [link_contains]
    link_regex = config.get("link_regex")
    exclude_contains = list(config.get("exclude_contains") or [])
    default_excludes = ["/search?", "/classify?page=", "/category/tags/0", "/manga-genre/", "/manga-tag/",
                        "/cate?", "/tag/0", "javascript:", "mailto:"]
    for item in default_excludes:
        if item not in exclude_contains:
            exclude_contains.append(item)
    require_cover = bool(config.get("require_cover", True))
    title_xpath = config.get("title_xpath")
    href_xpath = config.get("href_xpath")
    max_items = int(config.get("max_items", 80))
    base_host = urlparse(base_url).netloc.lower()
    records: Dict[str, Dict[str, str]] = {}
    order: List[str] = []
    for node in nodes:
        if not hasattr(node, "get"):
            continue
        anchor = node if getattr(node, "tag", "") == "a" else None
        if anchor is None:
            try:
                anchors = node.xpath(".//a[@href]")
            except Exception:
                anchors = []
            if not anchors:
                continue
            anchor = anchors[0]
        href = ""
        if href_xpath:
            href = _attr(node, href_xpath)
        if not href:
            href = anchor.get("href", "") or anchor.get("data-href", "")
        if not href:
            continue
        absolute = urljoin(base_url, href.strip())
        parsed = urlparse(absolute)
        if parsed.scheme not in ("http", "https"):
            continue
        if link_contains and not any(token in absolute for token in link_contains):
            continue
        if link_regex and not re.search(link_regex, absolute, re.I):
            continue
        if any(token in absolute for token in exclude_contains):
            continue
        if base_host and parsed.netloc.lower() not in (base_host, base_host.replace("www.", "")) and config.get("same_host", True):
            # allow common CDN/mobile host pairs only when same registrable-ish host
            if base_host.split(".")[-2:] != parsed.netloc.lower().split(".")[-2:]:
                continue
        cover = _cover_from_node(node, base_url, config)
        title_values = []
        if title_xpath:
            try:
                for value in node.xpath(title_xpath):
                    title_values.append(_text(value))
            except Exception:
                pass
        try:
            for element in node.xpath(
                    ".//*[contains(concat(' ', normalize-space(@class), ' '), ' title ') "
                    "or contains(concat(' ', normalize-space(@class), ' '), ' name ') "
                    "or contains(concat(' ', normalize-space(@class), ' '), ' itemTitle ')]"):
                title_values.append(_text(element))
        except Exception:
            pass
        title_values.extend([
            _text(anchor.get("title")), _text(anchor.get("aria-label")),
            _text(node.get("title") if hasattr(node, "get") else ""),
        ])
        for image in (node.xpath(".//img[@alt] | .//amp-img[@alt] | .//*[@role='img' and @title]") or [])[:2]:
            title_values.append(_text(image.get("alt") or image.get("title")))
        title_values.append(_text(anchor))
        title = best_title(*title_values)
        if absolute not in records:
            if not title and not cover:
                continue
            records[absolute] = {"title": title, "url": absolute, "cover_url": cover}
            order.append(absolute)
        else:
            record = records[absolute]
            if not record["title"] and title:
                record["title"] = title
            if not record["cover_url"] and cover:
                record["cover_url"] = cover
    cards: List[Dict[str, str]] = []
    for url in order:
        record = records[url]
        if not record["title"]:
            continue
        if require_cover and not record["cover_url"]:
            continue
        cards.append(record)
        if len(cards) >= max_items:
            break
    return cards
