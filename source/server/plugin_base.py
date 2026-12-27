"""Common site plugin contract and declarative browse delegation."""
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, List, Optional

from server import browse_engine
from server.category_parser import parse_category_cards
from server.models import ChapterImages, ChapterRef, ComicDetail, HomeFeed, HomeItem, HomeSection, ImageRef, PageResult
from server.refs import encode_ref
from urllib.parse import urljoin


BrowseError = browse_engine.BrowseError


class NotSupportedError(BrowseError):
    """The site does not provide a requested capability."""

    def __init__(self, capability: str) -> None:
        super().__init__("NOT_SUPPORTED", capability)


class AuthRequiredError(BrowseError):
    """The site requires an authenticated session."""

    def __init__(self, message: str = "authentication required") -> None:
        super().__init__("AUTH_REQUIRED", message)


class SitePlugin:
    """Base class for legacy-compatible and declarative site plugins."""

    SITE_NAME = ""
    SITE_URL = ""
    REQUIRES_LOGIN = False
    SUPPORTS_COOKIE_INPUT = False
    NEEDS_BROWSER = True
    HEALTH_PROBE_KEYWORD = ""
    HOME_MODE = "auto"
    # Pure HTTP plugins can opt into parallel chapter planning; browser plugins keep 1.
    PLAN_CONCURRENCY = 1
    CONFIG: Dict[str, Any] = {}
    # Each entry: {"id": "rexue", "name": "热血", "url": "https://...", "mode": "http"|"browser"}
    CATEGORIES: List[Dict[str, Any]] = []
    # Generic category page parser options (see server/category_parser.py).
    CATEGORY_CONFIG: Dict[str, Any] = {}

    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        self.crawler = ctx
        self.locators = getattr(ctx, "locators", {})
        self.image_attr = getattr(ctx, "image_attr", "src")

    def _browse_config(self) -> Dict[str, Any]:
        return dict(self.CONFIG.get("browse", {}))

    def _site_id(self) -> str:
        return str(self.CONFIG.get("site_id", self.SITE_NAME or self.__class__.__name__.lower()))

    @staticmethod
    def _best_title(*candidates: Any) -> str:
        """Pick the most complete title, preferring full titles over bare '第N话' fallbacks."""
        cleaned = []
        for value in candidates:
            if value is None:
                continue
            text = " ".join(str(value).split())
            if text:
                cleaned.append(text)
        if not cleaned:
            return ""
        generic = re.compile(r"^(?:第\s*)?\d+(?:\.\d+)?\s*[话話章回节節集卷部]?$")
        cleaned.sort(key=lambda text: (bool(generic.fullmatch(text)), -len(text)))
        return cleaned[0]

    def get_home_feed(self, page: int = 1) -> HomeFeed:
        """Return recommendations or the explicit search-only fallback."""
        config = self._browse_config()
        if not config.get("home"):
            return HomeFeed(site_id=self._site_id(), home_url=self.SITE_URL, status="search_only", sections=[], notice="该站点未配置首页推荐，可直接搜索漫画")
        return browse_engine.browse_home(self.ctx, config, self._site_id(), self.SITE_URL, page)

    def search_comics(self, keyword: str, page: int = 1) -> PageResult:
        """Search through the declarative site configuration."""
        config = self._browse_config()
        if not config.get("search"):
            raise NotSupportedError("search")
        return browse_engine.browse_search(self.ctx, config, self._site_id(), keyword, page)

    def get_comic_detail(self, comic_ref: str) -> ComicDetail:
        """Return a parsed comic detail page."""
        return browse_engine.browse_detail(self.ctx, self._browse_config(), self._site_id(), comic_ref)

    def list_chapters(self, comic_ref: str) -> List[ChapterRef]:
        """Return chapters from the detail contract."""
        return self.get_comic_detail(comic_ref).chapters

    def get_chapter_images(self, chapter_ref: str) -> ChapterImages:
        """Return image references from the chapter contract."""
        return browse_engine.browse_images(self.ctx, self._browse_config(), self._site_id(), chapter_ref)

    def get_categories(self) -> List[Dict[str, str]]:
        """Return category metadata recorded in the crawler file."""
        result = []
        raw = getattr(self.__class__, "CATEGORIES", None) or getattr(self, "CATEGORIES", None) or []
        seen = set()
        for index, entry in enumerate(raw):
            if isinstance(entry, dict):
                name = str(entry.get("name") or "").strip()
                cat_id = str(entry.get("id") or entry.get("slug") or name or index).strip()
                url = str(entry.get("url") or "").strip()
                mode = str(entry.get("mode") or "").strip()
                section_id = str(entry.get("section_id") or "").strip()
                parser = entry.get("parser") if isinstance(entry.get("parser"), dict) else None
            elif isinstance(entry, (list, tuple)) and len(entry) >= 2:
                name, url = str(entry[0]).strip(), str(entry[1]).strip()
                cat_id, mode, section_id, parser = name, "", "", None
            else:
                continue
            if not name:
                continue
            if not cat_id or cat_id in seen:
                cat_id = "%s_%d" % (cat_id or "category", index)
            if cat_id in seen:
                continue
            seen.add(cat_id)
            item = {"id": cat_id, "name": name, "url": url, "mode": mode}
            if section_id:
                item["section_id"] = section_id
            if parser:
                item["parser"] = parser
            result.append(item)
        return result

    def _find_category(self, category_id: str) -> Optional[Dict[str, Any]]:
        target = str(category_id or "").strip()
        for item in self.get_categories():
            if target and target in (item.get("id"), item.get("name")):
                return item
        return None

    def get_category_feed(self, category_id: str, page: int = 1) -> HomeFeed:
        """Fetch comics for one category using generic request/browser parsing."""
        category = self._find_category(category_id)
        if category is None:
            raise NotSupportedError("category:%s" % category_id)
        if category.get("section_id"):
            home = self.get_home_feed(page)
            for section in home.sections:
                if section.id == category["section_id"] or section.title == category.get("name"):
                    return HomeFeed(site_id=self._site_id(), home_url=home.home_url, status="ok",
                                    sections=[section], source_urls=home.source_urls)
            return HomeFeed(site_id=self._site_id(), home_url=home.home_url, status="search_only",
                            sections=[], notice="该分类暂无漫画")
        url = str(category.get("url") or "").strip()
        if not url:
            raise NotSupportedError("category:%s" % category_id)
        url = urljoin(self.SITE_URL, url)
        config = dict(getattr(self.__class__, "CATEGORY_CONFIG", {}) or {})
        if isinstance(category.get("parser"), dict):
            config.update(category["parser"])
        page = max(1, int(page or 1))
        if page > 1:
            page_param = str(config.get("page_param") or category.get("page_param") or "page")
            template = config.get("page_url_template") or category.get("page_url_template")
            if template:
                url = template.format(url=url, page=page)
            elif ("%s=" % page_param) not in url:
                url = url + ("&" if "?" in url else "?") + "%s=%d" % (page_param, page)
        mode = str(category.get("mode") or config.get("mode") or "http")
        wait_xpath = config.get("wait_xpath")
        scroll_times = int(config.get("scroll_times", 0) or 0)
        timeout = int(config.get("timeout", 30) or 30)

        def fetch(fetch_mode: str) -> Any:
            fetch_html = getattr(self.ctx, "fetch_html", None)
            if not callable(fetch_html):
                raise NotSupportedError("category:%s" % category_id)
            return fetch_html(url, mode=fetch_mode, wait_xpath=wait_xpath,
                              scroll_times=scroll_times, timeout=timeout)

        cards = []
        try:
            cards = parse_category_cards(fetch(mode), url, config)
        except Exception:
            cards = []
        if not cards and mode != "browser":
            try:
                cards = parse_category_cards(fetch("browser"), url, config)
            except Exception:
                cards = []
        referer = config.get("image_referer") or self.CONFIG.get("image_referer") or self.SITE_URL
        image_decrypt = config.get("decrypt") or self.CONFIG.get("decrypt")
        items = []
        encode_item_ref = getattr(self, "_ref_for_url", encode_ref)
        for card in cards:
            cover_url = card.get("cover_url") or ""
            items.append(HomeItem(
                title=card["title"], comic_ref=encode_item_ref(card["url"]), detail_url=card["url"],
                cover=ImageRef(url=cover_url, referer=referer, decrypt=image_decrypt) if cover_url else None,
                cover_url=cover_url,
                source_urls={"category_url": url, "detail_url": card["url"], "cover_url": cover_url},
            ))
        section = HomeSection(id=category["id"], title=category["name"], layout="grid", items=items,
                              section_url=url, source_urls={"category_url": url})
        return HomeFeed(site_id=self._site_id(), home_url=url,
                        status="ok" if items else "search_only", sections=[section] if items else [],
                        notice="" if items else "该分类暂未解析到漫画",
                        source_urls={"category_url": url})

    def build_download_plan(self, comic: ComicDetail, chapters: List[ChapterRef], progress_cb: Optional[Callable[..., Any]] = None) -> List[Dict[str, Any]]:
        """Build the legacy downloader's chapter dictionaries from image refs."""
        plans = []
        browser_render = bool(self.CONFIG.get("browser_render"))
        total = len(chapters)
        workers = max(1, min(int(getattr(self, "PLAN_CONCURRENCY", 1) or 1), total or 1))
        if workers <= 1:
            for done, chapter in enumerate(chapters, 1):
                try:
                    images = self.get_chapter_images(chapter.chapter_ref)
                except BrowseError as exc:
                    # Auth/capability errors affect the whole site session; content
                    # errors (blocked/empty chapter, single-chapter timeout, ...) must
                    # only skip that chapter instead of aborting a multi-chapter plan.
                    if isinstance(exc, (AuthRequiredError, NotSupportedError)):
                        raise
                    print("章节解析失败，已跳过：第%s章 %s（%s）" % (
                        chapter.index, chapter.title, str(exc)[:120]))
                    if progress_cb is not None:
                        progress_cb(done, total)
                    continue
                hrefs = [] if browser_render else [ref.url for ref in images.images]
                plans.append({"chapter_num": chapter.index, "title": chapter.title, "herf_list": hrefs, "url": chapter.url, "index": chapter.index})
                if progress_cb is not None:
                    progress_cb(done, total)
            return plans

        results = [None] * total

        def parse(index, chapter):
            try:
                return index, self.get_chapter_images(chapter.chapter_ref), None
            except BrowseError as exc:
                if isinstance(exc, (AuthRequiredError, NotSupportedError)):
                    raise
                return index, None, exc

        done = 0
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="plan") as executor:
            futures = [executor.submit(parse, index, chapter) for index, chapter in enumerate(chapters)]
            try:
                for future in as_completed(futures):
                    index, images, exc = future.result()
                    results[index] = (images, exc)
                    done += 1
                    if progress_cb is not None:
                        progress_cb(done, total)
            except BaseException:
                for future in futures:
                    future.cancel()
                raise
        for index, chapter in enumerate(chapters):
            images, exc = results[index]
            if exc is not None:
                print("章节解析失败，已跳过：第%s章 %s（%s）" % (
                    chapter.index, chapter.title, str(exc)[:120]))
                continue
            hrefs = [] if browser_render else [ref.url for ref in images.images]
            plans.append({"chapter_num": chapter.index, "title": chapter.title, "herf_list": hrefs, "url": chapter.url, "index": chapter.index})
        return plans
