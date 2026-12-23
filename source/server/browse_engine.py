"""Small declarative XPath browse engine; browser lifecycle stays in the session layer."""
import re
from html import unescape
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote_plus

from lxml.etree import ParserError
from lxml import html

from server.models import ChapterImages, ChapterRef, ComicDetail, ComicSummary, HomeFeed, HomeItem, HomeSection, ImageRef, PageResult
from server.refs import encode_ref, normalize_url


class BrowseError(Exception):
    """A structured failure while parsing a configured page."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def __str__(self) -> str:
        return "%s: %s" % (self.code, self.message)


def _text(value: Any) -> str:
    if hasattr(value, "text_content"):
        value = value.text_content()
    return re.sub(r"\s+", " ", unescape(str(value or ""))).strip()


def _candidates(selector: str) -> List[str]:
    return [part.strip() for part in str(selector or "").split("|") if part.strip()]


def _xpath(node: Any, selector: str) -> List[Any]:
    try:
        return list(node.xpath(selector)) if selector else []
    except (ValueError, TypeError):
        return []


def xpath_first(node: Any, selector: str, attribute: Optional[str] = None) -> str:
    """Return the first non-empty XPath result, normalizing its whitespace."""
    for candidate in _candidates(selector):
        for value in _xpath(node, candidate):
            if attribute and hasattr(value, "get"):
                value = value.get(attribute, "")
            result = _text(value)
            if result:
                return result
    return ""


def xpath_values(node: Any, selector: str) -> List[str]:
    """Return all non-empty values from the first XPath candidate that matches."""
    for candidate in _candidates(selector):
        values = [_text(value) for value in _xpath(node, candidate)]
        values = [value for value in values if value]
        if values:
            return values
    return []


def abs_url(base: str, href: str) -> str:
    """Resolve an HTTP(S) link and reject javascript/data/file links."""
    return normalize_url(base, href)


def _image_href(node: Any, selector: str) -> str:
    """Read an image element using configured or standard lazy-load attributes."""
    attributes = _candidates(selector) or ["src", "data-src", "data-original", "data-lazy-src"]
    for attribute in attributes:
        value = _text(node.get(attribute, "")) if hasattr(node, "get") else ""
        if value:
            return value
    return ""


def _document(ctx: Any, url: str, cfg: Dict[str, Any]) -> Tuple[Any, str]:
    final_url = url
    content = ctx.fetch_html(url, mode=cfg.get("mode", "http"), wait_xpath=cfg.get("wait_xpath"), scroll_times=cfg.get("scroll_times", 0))
    if isinstance(content, bytes):
        content = content.decode("utf-8", errors="replace")
    try:
        return html.fromstring(str(content)), final_url
    except ParserError as exc:
        raise BrowseError("PARSE_EMPTY", "page returned no parseable HTML") from exc


def _url(template: str, values: Dict[str, Any]) -> str:
    return str(template).format(**values)


def _site_id(config: Dict[str, Any], fallback: str) -> str:
    return str(config.get("site_id", fallback))


def _make_ref(url: str, node: Any, cfg: Dict[str, Any]) -> str:
    maker = cfg.get("make_comic_ref")
    if callable(maker):
        return str(maker(url, node))
    ref_attr = cfg.get("ref_attr")
    value = node.get(ref_attr, "") if ref_attr and hasattr(node, "get") else ""
    return encode_ref(_text(value) or url)


def _card(node: Any, base: str, cfg: Dict[str, Any], site_id: str) -> Optional[ComicSummary]:
    title = xpath_first(node, cfg.get("title", ""))
    href = xpath_first(node, cfg.get("href", ""))
    try:
        detail_url = abs_url(base, href)
    except ValueError:
        return None
    if not title or not detail_url:
        return None
    cover = ""
    try:
        cover_nodes = _xpath(node, cfg.get("cover", ""))
        cover = abs_url(base, _image_href(cover_nodes[0], "src|data-src|data-original|data-lazy-src")) if cover_nodes else ""
    except ValueError:
        cover = ""
    tags = xpath_values(node, cfg.get("tags", ""))
    return ComicSummary(site_id=site_id, comic_ref=_make_ref(detail_url, node, cfg), title=title, cover=ImageRef(url=cover) if cover else None, cover_url=cover, detail_url=detail_url, tags=tags, subtitle=xpath_first(node, cfg.get("subtitle", "")), source_urls={"detail_url": detail_url, "cover_url": cover})


def parse_cards(document: Any, base: str, cfg: Dict[str, Any], site_id: str) -> List[ComicSummary]:
    """Parse card nodes with title and safe detail links."""
    result = []
    seen = set()
    for node in _xpath(document, cfg.get("card", cfg.get("item", ""))):
        card = _card(node, base, cfg, site_id)
        if card is not None and card.comic_ref not in seen:
            seen.add(card.comic_ref)
            result.append(card)
    return result


def browse_home(ctx: Any, config: Dict[str, Any], site_id: str, site_url: str, page: int = 1) -> HomeFeed:
    """Fetch and parse configured home sections."""
    cfg = config.get("home")
    if not cfg:
        return HomeFeed(site_id=site_id, home_url=site_url, status="search_only", notice="该站点未配置首页推荐，可直接搜索漫画", sections=[])
    url = _url(cfg.get("url", site_url), {"page": page})
    document, final_url = _document(ctx, url, cfg)
    sections = []
    for section_cfg in cfg.get("sections", []):
        containers = _xpath(document, section_cfg.get("container", ""))
        if not containers:
            raise BrowseError("PARSE_EMPTY", "home section %s has no container" % section_cfg.get("id", ""))
        items = []
        for container in containers:
            for node in _xpath(container, section_cfg.get("item", "")):
                card_cfg = dict(section_cfg)
                card_cfg["href"] = section_cfg.get("href", ".//a/@href")
                card = _card(node, final_url, card_cfg, site_id)
                if card is not None:
                    section_url = section_cfg.get("section_url", "")
                    try:
                        section_url = abs_url(final_url, section_url) if section_url else ""
                    except ValueError:
                        section_url = ""
                    chapter_url = ""
                    chapter_href = xpath_first(node, section_cfg.get("chapter_href", ""))
                    if chapter_href:
                        try:
                            chapter_url = abs_url(final_url, chapter_href)
                        except ValueError:
                            chapter_url = ""
                    items.append(HomeItem(title=card.title, comic_ref=card.comic_ref, detail_url=card.detail_url, cover=card.cover, cover_url=card.cover_url, tags=card.tags, subtitle=card.subtitle, chapter_url=chapter_url, chapter_ref=encode_ref(chapter_url) if chapter_url else "", source_urls={"home_url": final_url, "section_url": section_url, "detail_url": card.detail_url, "cover_url": card.cover_url}))
        limit = int(section_cfg.get("limit", 20))
        if not items and section_cfg.get("item"):
            raise BrowseError("PARSE_EMPTY", "home section %s has no cards" % section_cfg.get("id", ""))
        section_url = ""
        configured_section_url = section_cfg.get("section_url", "")
        if configured_section_url:
            try:
                section_url = abs_url(final_url, configured_section_url)
            except ValueError:
                section_url = ""
        sections.append(HomeSection(id=str(section_cfg.get("id", "")), title=str(section_cfg.get("section_title", section_cfg.get("title", ""))), layout=str(section_cfg.get("layout", "grid")), section_url=section_url, items=items[:limit], source_urls={"home_url": final_url, "section_url": section_url}))
    return HomeFeed(site_id=site_id, home_url=final_url, status="ok", sections=sections, source_urls={"home_url": final_url})


def browse_search(ctx: Any, config: Dict[str, Any], site_id: str, keyword: str, page: int = 1) -> PageResult:
    """Fetch and parse a configured search page."""
    cfg = config.get("search")
    if not cfg:
        raise BrowseError("NOT_SUPPORTED", "search")
    actual_page = page if "page" in cfg.get("url_template", "") else cfg.get("page_start", 1) + page - 1
    url = _url(cfg.get("url_template", ""), {"keyword": quote_plus(keyword), "page": actual_page, "page_param": cfg.get("page_param", "page")})
    document, final_url = _document(ctx, url, cfg)
    items = parse_cards(document, final_url, cfg, site_id)
    if not _xpath(document, cfg.get("card", "")):
        raise BrowseError("PARSE_EMPTY", "search has no cards")
    next_href = xpath_first(document, cfg.get("next", ""))
    return PageResult(site_id=site_id, items=items, page=page, has_more=bool(next_href), source_url=final_url, source_urls={"search_url": final_url})


def _detail_url(config: Dict[str, Any], comic_ref: str) -> str:
    from server.refs import decode_ref
    raw = decode_ref(comic_ref)
    return _url(config.get("url_template", "{comic_url}"), {"comic_ref": comic_ref, "comic_url": raw, "ref": comic_ref})


def browse_detail(ctx: Any, config: Dict[str, Any], site_id: str, comic_ref: str) -> ComicDetail:
    """Fetch a comic detail page and deduplicate its chapters."""
    cfg = config.get("detail") or {}
    detail_url = _detail_url(cfg, comic_ref)
    document, final_url = _document(ctx, detail_url, cfg)
    title = xpath_first(document, cfg.get("title", ""))
    cover_url = ""
    try:
        cover_nodes = _xpath(document, cfg.get("cover", ""))
        cover_url = abs_url(final_url, _image_href(cover_nodes[0], "src|data-src|data-original|data-lazy-src")) if cover_nodes else ""
    except ValueError:
        pass
    chapter_cfg = cfg.get("chapters", {})
    chapters = []
    seen = set()
    for node in _xpath(document, chapter_cfg.get("item", "")):
        href = xpath_first(node, chapter_cfg.get("href", ""))
        try:
            chapter_url = abs_url(final_url, href)
        except ValueError:
            continue
        if chapter_url in seen:
            continue
        seen.add(chapter_url)
        index = len(chapters) + 1
        chapter_title = xpath_first(node, chapter_cfg.get("title", "")) or "第%d章" % index
        chapters.append(ChapterRef(chapter_ref=_make_ref(chapter_url, node, chapter_cfg), index=index, title=chapter_title, url=chapter_url, locked=bool(xpath_first(node, chapter_cfg.get("locked", ""))), source_urls={"detail_url": final_url, "chapter_url": chapter_url}))
    if cfg.get("reverse_chapters"):
        chapters = [ChapterRef(chapter_ref=item.chapter_ref, index=index, title=item.title, url=item.url, locked=item.locked, source_urls=item.source_urls) for index, item in enumerate(reversed(chapters), 1)]
    return ComicDetail(site_id=site_id, comic_ref=comic_ref, title=title, cover_url=cover_url, detail_url=final_url, author=xpath_first(document, cfg.get("author", "")), description=xpath_first(document, cfg.get("description", "")), status=xpath_first(document, cfg.get("status", "")), tags=xpath_values(document, cfg.get("tags", "")), chapters=chapters, source_urls={"detail_url": final_url, "cover_url": cover_url})


def browse_images(ctx: Any, config: Dict[str, Any], site_id: str, chapter_ref: str) -> ChapterImages:
    """Fetch chapter image references without starting a browser."""
    from server.refs import decode_ref
    cfg = config.get("images") or {}
    chapter_url = decode_ref(chapter_ref)
    url = _url(cfg.get("url_template", "{chapter_url}"), {"chapter_ref": chapter_ref, "chapter_url": chapter_url, "ref": chapter_ref})
    if cfg.get("preview_supported", True) is False:
        return ChapterImages(site_id=site_id, chapter_ref=chapter_ref, images=[], preview_supported=False, reason="preview disabled", source_urls={"chapter_url": url})
    document, final_url = _document(ctx, url, cfg)
    images = []
    attr_selector = cfg.get("attr", "src|data-src|data-original|data-lazy-src")
    referer = _url(cfg.get("referer", "{chapter_url}"), {"chapter_url": chapter_url, "chapter_ref": chapter_ref, "ref": chapter_ref})
    for node in _xpath(document, cfg.get("image_xpath", "")):
        image_url = ""
        for attr in _candidates(attr_selector):
            image_url = _text(node.get(attr, "")) if hasattr(node, "get") else ""
            if image_url:
                break
        try:
            image_url = abs_url(final_url, image_url)
        except ValueError:
            continue
        images.append(ImageRef(url=image_url, referer=referer, decrypt=cfg.get("decrypt"), source_urls={"chapter_url": final_url, "image_url": image_url}))
    return ChapterImages(site_id=site_id, chapter_ref=chapter_ref, title=xpath_first(document, cfg.get("title", "")), images=images, total=len(images), preview_supported=True, source_urls={"chapter_url": final_url})
