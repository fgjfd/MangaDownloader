"""Compatibility bridge for old ``search_comic`` crawler plugins."""
from typing import Any, Dict, List, Optional

from server.models import ChapterImages, ChapterRef, ComicDetail, ComicSummary, HomeFeed, ImageRef
from server.plugin_base import NotSupportedError, SitePlugin
from server.refs import encode_ref


class LegacySiteAdapter(SitePlugin):
    """Expose search and limited chapter access for a legacy plugin.

    Chromium tabs are intentionally not persisted across calls.  Tab-backed
    plugins therefore guarantee only the search snippet unless their old
    methods can operate on the cached target during this adapter lifetime.
    """

    legacy = True

    def __init__(self, plugin: Any, ctx: Any = None, config: Optional[Dict[str, Any]] = None):
        self.plugin = plugin
        self.config = config if isinstance(config, dict) else getattr(plugin, "CONFIG", {}) or {}
        super().__init__(ctx if ctx is not None else getattr(plugin, "crawler", plugin))
        self.CONFIG = self.config
        self._comic_info: Optional[Dict[str, Any]] = None
        self._target = None

    def _site_id(self) -> str:
        return str(self.config.get("site_id", getattr(self.plugin, "SITE_NAME", "legacy")))

    def get_home_feed(self, page: int = 1) -> HomeFeed:
        return HomeFeed(site_id=self._site_id(), home_url=getattr(self.plugin, "SITE_URL", ""),
                        status="search_only", notice="该站点为旧式插件，仅支持按名称搜索", sections=[])

    def _cover(self, url: str) -> Optional[ImageRef]:
        if not url:
            return None
        return ImageRef(url=str(url), referer=self.config.get("image_referer"))

    def search_comics(self, keyword: str, page: int = 1):
        result = self.plugin.search_comic(keyword)
        if isinstance(result, tuple) and result:
            result = result[0]
        if isinstance(result, dict):
            self._comic_info = result
            comic_id = result.get("comic_id")
            detail_url = result.get("detail_url", "")
            raw_ref = str(comic_id) if comic_id is not None else str(detail_url or keyword)
            return_page = ComicSummary(
                site_id=self._site_id(), comic_ref=encode_ref(raw_ref),
                title=str(result.get("title") or keyword), cover=self._cover(result.get("cover_url", "")),
                cover_url=str(result.get("cover_url", "")), detail_url=str(detail_url),
                tags=[], source_urls={"detail_url": detail_url} if detail_url else {})
            return self._page([return_page], page)
        if not hasattr(result, "url"):
            raise NotSupportedError("search")
        self._target = result
        url = str(getattr(result, "url", ""))
        title = str(getattr(result, "title", "") or keyword)
        cover_url = ""
        cover_getter = getattr(self.plugin, "get_cover_image", None)
        if callable(cover_getter):
            try:
                cover_url = cover_getter(result) or ""
            except Exception:
                cover_url = ""
        summary = ComicSummary(site_id=self._site_id(), comic_ref=encode_ref(url), title=title,
                               cover=self._cover(cover_url), cover_url=cover_url, detail_url=url,
                               tags=[], source_urls={"detail_url": url})
        return self._page([summary], page)

    def _page(self, items: List[ComicSummary], page: int):
        from server.models import PageResult
        return PageResult(site_id=self._site_id(), items=items, page=page, has_more=False)

    def get_comic_detail(self, comic_ref: str) -> ComicDetail:
        info = self._comic_info
        if not isinstance(info, dict):
            raise NotSupportedError("get_comic_detail")
        chapters = []
        for index, chapter in enumerate(info.get("chapters", []) or [], 1):
            url = str(chapter.get("url") or chapter.get("id") or chapter.get("cid") or index)
            chapters.append(ChapterRef(chapter_ref=encode_ref(url), index=index,
                                       title=str(chapter.get("title", "")), url=url,
                                       source_urls={"detail_url": url}))
        return ComicDetail(site_id=self._site_id(), comic_ref=comic_ref,
                           title=str(info.get("title", "")), cover=self._cover(info.get("cover_url", "")),
                           cover_url=str(info.get("cover_url", "")), chapters=chapters)

    def get_chapter_images(self, chapter_ref: str) -> ChapterImages:
        info = self._comic_info
        if not isinstance(info, dict):
            raise NotSupportedError("get_chapter_images")
        chapters = info.get("chapters", []) or []
        decoded = None
        try:
            from server.refs import decode_ref
            decoded = decode_ref(chapter_ref)
        except ValueError:
            decoded = chapter_ref
        index = 0
        for candidate_index, chapter in enumerate(chapters, 1):
            values = [str(chapter.get(key, "")) for key in ("url", "id", "cid")]
            if decoded in values:
                index = candidate_index
                break
        if index == 0:
            raise NotSupportedError("get_chapter_images")
        collector = getattr(self.plugin, "collect_chapters_images", None)
        if not callable(collector):
            raise NotSupportedError("get_chapter_images")
        try:
            raw = collector(self._target, chapter_start=index, chapter_end=index)
        except Exception as exc:
            raise NotSupportedError("get_chapter_images: {}".format(exc))
        row = raw[0] if raw else {}
        referer = self.config.get("image_referer")
        images = [ImageRef(url=str(url), referer=referer) for url in row.get("herf_list", [])]
        return ChapterImages(site_id=self._site_id(), chapter_ref=chapter_ref,
                             title=str(row.get("title", "")), index=index, images=images,
                             total=len(images), source_urls={"chapter_url": row.get("url", "")})
