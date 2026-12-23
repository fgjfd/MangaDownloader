# 登录要求：需要登录
# Cookie 支持：支持，用户可在诊断页填写 Cookie
# 登录说明：免费内容可浏览/搜索；部分章节需登录并填写 Cookie；详情页当前受站点改版影响暂不可用
import json
import re
import time
from urllib.parse import quote, urljoin, urlparse

from lxml import html

from server.browse_engine import BrowseError
from server.models import (ChapterImages, ChapterRef, ComicDetail, ComicSummary, HomeFeed,
                            HomeItem, HomeSection, ImageRef, PageResult)
from server.plugin_base import NotSupportedError, SitePlugin
from server.plugin_support.http import fetch_html_text
from server.refs import decode_ref, encode_ref

# 站点登录标注：REQUIRES_LOGIN=True；SUPPORTS_COOKIE_INPUT=True；免费内容可浏览/搜索；部分章节需登录并填写 Cookie；详情页当前受站点改版影响暂不可用

class BoluobaoCrawler(SitePlugin):
    SITE_NAME = "菠萝包"
    SITE_URL = "https://manhua.sfacg.com/"

    CATEGORIES = [
        {'id': 'rexue', 'name': '热血', 'url': 'https://manhua.sfacg.com/catalog/?tid=1'},
        {'id': 'xiaoyuan', 'name': '校园', 'url': 'https://manhua.sfacg.com/catalog/?tid=2'},
        {'id': 'tuili', 'name': '推理', 'url': 'https://manhua.sfacg.com/catalog/?tid=3'},
        {'id': 'jizhan', 'name': '机战', 'url': 'https://manhua.sfacg.com/catalog/?tid=4'},
        {'id': 'maoxian', 'name': '冒险', 'url': 'https://manhua.sfacg.com/catalog/?tid=5'},
        {'id': 'yundong', 'name': '运动', 'url': 'https://manhua.sfacg.com/catalog/?tid=6'},
        {'id': 'chunai', 'name': '纯爱', 'url': 'https://manhua.sfacg.com/catalog/?tid=7'},
        {'id': 'gaoxiao', 'name': '搞笑', 'url': 'https://manhua.sfacg.com/catalog/?tid=8'},
        {'id': 'kehuan', 'name': '科幻', 'url': 'https://manhua.sfacg.com/catalog/?tid=9'},
        {'id': 'mohuan', 'name': '魔幻', 'url': 'https://manhua.sfacg.com/catalog/?tid=10'},
        {'id': 'shehui', 'name': '社会', 'url': 'https://manhua.sfacg.com/catalog/?tid=12'},
        {'id': 'aiqing', 'name': '爱情', 'url': 'https://manhua.sfacg.com/catalog/?tid=13'},
        {'id': 'wuxia', 'name': '武侠', 'url': 'https://manhua.sfacg.com/catalog/?tid=14'},
        {'id': 'wenqing', 'name': '温情', 'url': 'https://manhua.sfacg.com/catalog/?tid=15'},
    ]
    CATEGORY_CONFIG = {'mode': 'http', 'link_contains': ['/mh/'], 'wait_xpath': '//a[contains(@href,"/mh/")]'}
    REQUIRES_LOGIN = True
    SUPPORTS_COOKIE_INPUT = True
    # 登录说明：免费内容可浏览/搜索；部分章节需登录并填写 Cookie；详情页当前受站点改版影响暂不可用
    LOGIN_NOTE = "免费内容可浏览/搜索；部分章节需登录并填写 Cookie；详情页当前受站点改版影响暂不可用"
    NEEDS_BROWSER = False
    PREVIEW_SUPPORTED = False
    HOME_MODE = "recommendations"
    HEALTH_PROBE_KEYWORD = "闭嘴恶龙"

    CONFIG = {
        "site_id": "boluobao_crawler",
        "site_url": SITE_URL,
        "locators": {
            "search_result": "xpath://a[contains(@href, '/mh/')][.//img][1]",
            "cover_image": "xpath://img[contains(@class, 'cover') or @data-src or @src][1]",
            "chapter_list": "xpath://a[contains(@class, 'chapter') or contains(@href, '/read/') or contains(@href, '/chapter/')]",
            "chapter_link": "xpath://a[contains(@class, 'chapter') or contains(@href, '/read/') or contains(@href, '/chapter/')][1]",
            "chapter_image": "xpath://img",
        },
        "image_attr": "src",
        "chapter_group_size": None,
        "api_mode": True,
        "image_referer": SITE_URL,
        "browse": {"site_id": "boluobao_crawler"},
    }

    def __init__(self, crawler):
        super().__init__(crawler)

    @staticmethod
    def _text(value):
        return " ".join(str(value or "").split())

    @staticmethod
    def _absolute(base, href):
        value = (href or "").strip()
        if not value:
            return ""
        result = urljoin(base, value)
        return result if urlparse(result).scheme in ("http", "https") else ""

    @classmethod
    def _document(cls, source):
        if isinstance(source, bytes):
            source = source.decode("utf-8", errors="replace")
        return html.fromstring(str(source or "<html></html>"))

    @classmethod
    def _cover(cls, node, base):
        images = [node] if getattr(node, "tag", "") == "img" else node.xpath(".//img")
        for image in images:
            for attr in ("src", "data-src", "data-original", "data-lazy-src"):
                cover = cls._absolute(base, image.get(attr, ""))
                if cover:
                    return cover
        return ""

    @classmethod
    def _card_values(cls, source, base):
        cards = []
        seen = set()
        document = cls._document(source)
        for anchor in document.xpath('//a[contains(@href, "/mh/")]'):
            detail_url = cls._absolute(base, anchor.get("href", "")).rstrip("/")
            if not detail_url or detail_url in seen:
                continue
            images = anchor.xpath(".//img")
            title = cls._text(anchor.get("title"))
            if not title and images:
                title = cls._text(images[0].get("alt"))
            if not title:
                title = cls._text(anchor.text_content())
            if not title:
                continue
            cover = cls._cover(anchor, base)
            seen.add(detail_url)
            cards.append((title, detail_url, cover))
        return cards

    def _fetch(self, url, mode="http", wait_xpath=None):
        return fetch_html_text(self.ctx, url, mode=mode, wait_xpath=wait_xpath, timeout=20)

    def _api_json(self, url):
        source = self._fetch(url, mode="http")
        try:
            data = json.loads(source)
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def get_home_feed(self, page=1):
        del page
        api_url = "https://manhua.sfacg.com/ajax/Common.ashx?op=getComics&pi=0&ps=20&typeId=-1&sort=hot"
        cards = []
        data = self._api_json(api_url)
        if isinstance(data, dict) and isinstance(data.get("data"), dict):
            for entry in data["data"].get("comics", []) or []:
                if not isinstance(entry, dict):
                    continue
                folder = str(entry.get("folderName") or "").strip("/")
                title = self._text(entry.get("comicName"))
                cover = str(entry.get("comicCover") or "").strip()
                if not folder or not title:
                    continue
                detail_url = "https://manhua.sfacg.com/mh/{}/".format(folder)
                cards.append((title, detail_url, cover))
        if not cards:
            source = self._fetch(self.SITE_URL, mode="http")
            cards = self._card_values(source, self.SITE_URL)
        items = [HomeItem(title=title, comic_ref=encode_ref(detail_url), detail_url=detail_url,
                          cover=ImageRef(url=cover, referer=self.SITE_URL) if cover else None,
                          cover_url=cover, source_urls={"home_url": self.SITE_URL, "api_url": api_url,
                                                        "detail_url": detail_url, "cover_url": cover})
                 for title, detail_url, cover in cards]
        section = HomeSection(id="recommendations", title="推荐", layout="grid", section_url=self.SITE_URL,
                              items=items, source_urls={"home_url": self.SITE_URL})
        return HomeFeed(site_id=self._site_id(), home_url=self.SITE_URL,
                        status="ok" if items else "search_only",
                        notice="" if items else "首页暂无可解析推荐，请使用站内搜索",
                        sections=[section] if items else [], source_urls={"home_url": self.SITE_URL})

    def search_comics(self, keyword, page=1):
        search_url = "https://manhua.sfacg.com/ajax/common.ashx?op=search&keyword={}".format(quote(keyword))
        data = self._api_json(search_url)
        rows = data.get("data", []) if isinstance(data, dict) else []
        items = []
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                detail_url = str(row.get("url") or "").replace("http://", "https://").strip()
                title = self._text(row.get("clearTitle")) or re.sub(r"<[^>]+>", "", str(row.get("title") or ""))
                title = self._text(title)
                if not detail_url or not title:
                    continue
                items.append(ComicSummary(
                    site_id=self._site_id(), comic_ref=encode_ref(detail_url), title=title,
                    detail_url=detail_url,
                    source_urls={"search_url": search_url, "detail_url": detail_url}))
        return PageResult(site_id=self._site_id(), items=items, page=page, has_more=False,
                          source_url=search_url, source_urls={"search_url": search_url})

    def get_comic_detail(self, comic_ref):
        detail_url = decode_ref(comic_ref)
        source = self._fetch(detail_url, wait_xpath=self.CONFIG["locators"]["chapter_list"])
        raw_text = source.decode("utf-8", errors="replace") if isinstance(source, bytes) else str(source or "")
        if len(raw_text) < 5000 and ("页面找不到了" in raw_text or "页面找不到" in raw_text or "404" in raw_text):
            raise BrowseError("NOT_FOUND", "菠萝包详情页已失效（站点返回“页面找不到了”）")
        document = self._document(source)
        title_values = document.xpath("//h1//text() | //title/text()")
        title = next((self._text(value) for value in title_values if self._text(value)), "")
        cover_nodes = document.xpath("//img[contains(@class, 'cover')] | //img[@data-src] | //img[@src]")
        cover = self._cover(cover_nodes[0], detail_url) if cover_nodes else ""
        author_nodes = document.xpath("//*[contains(@class, 'author')]")
        description_nodes = document.xpath("//*[contains(@class, 'description') or contains(@class, 'intro')] | //meta[@name='description']")
        entries = []
        seen = set()
        for node in document.xpath(self.CONFIG["locators"]["chapter_list"][6:]):
            chapter_url = self._absolute(detail_url, node.get("href", ""))
            if not chapter_url or chapter_url in seen:
                continue
            seen.add(chapter_url)
            chapter_title = self._best_title(node.get('title'), node.get('aria-label'),
                                             self._text(node.text_content()), "第%d章" % (len(entries) + 1))
            entries.append((chapter_url, chapter_title))
        entries.reverse()
        chapters = [ChapterRef(chapter_ref=encode_ref(url), index=index, title=chapter_title, url=url,
                               source_urls={"detail_url": detail_url, "chapter_url": url})
                    for index, (url, chapter_title) in enumerate(entries, 1)]
        if not chapters:
            raise BrowseError("PARSE_EMPTY", "详情页没有章节")
        author = self._text(author_nodes[0].text_content()) if author_nodes else ""
        description = self._text((description_nodes[0].get("content") or description_nodes[0].text_content()) if description_nodes else "")
        return ComicDetail(
            site_id=self._site_id(), comic_ref=comic_ref, title=title, cover=ImageRef(url=cover, referer=self.SITE_URL) if cover else None,
            cover_url=cover, detail_url=detail_url, author=author, description=description,
            chapters=chapters, source_urls={"detail_url": detail_url, "cover_url": cover},
        )

    def _new_chapter_tab(self, chapter_url):
        page = getattr(self.crawler, "page", None)
        if page is not None and hasattr(page, "new_tab"):
            return page.new_tab(chapter_url)
        tab = getattr(self.crawler, "tab", None)
        if tab is not None and hasattr(tab, "new_tab"):
            return tab.new_tab(chapter_url)
        raise BrowseError("NO_IMAGES", "没有可用的浏览器章节标签页")

    @staticmethod
    def _get_packet_images(packet, chapter_url):
        body = getattr(getattr(packet, "response", None), "body", None)
        if isinstance(body, dict):
            data = body
        else:
            try:
                data = json.loads(body or "")
            except (TypeError, ValueError):
                raise BrowseError("NO_IMAGES", "getPics 返回了无效 JSON")
        if data.get("status") != 200 or not isinstance(data.get("data"), list):
            raise BrowseError("NO_IMAGES", "getPics 没有返回图片列表")
        images = []
        for value in data["data"]:
            if isinstance(value, str):
                absolute = BoluobaoCrawler._absolute(chapter_url, value)
                if absolute and absolute not in images:
                    images.append(absolute)
        if not images:
            raise BrowseError("NO_IMAGES", "getPics 图片列表为空")
        return images

    def _listen_images(self, chapter_url, timeout=10):
        chapter_tab = self._new_chapter_tab(chapter_url)
        try:
            chapter_tab.listen.start("getPics")
            chapter_tab.refresh()
            packet = chapter_tab.listen.wait(timeout=timeout)
            return self._get_packet_images(packet, chapter_url)
        except BrowseError:
            raise
        except (TimeoutError, TypeError, ValueError, AttributeError, KeyError) as exc:
            raise BrowseError("NO_IMAGES", "监听 getPics 失败: %s" % exc)
        finally:
            try:
                chapter_tab.listen.stop()
            except (AttributeError, TypeError):
                pass
            try:
                chapter_tab.close()
            except (AttributeError, TypeError):
                pass

    def get_chapter_images(self, chapter_ref):
        chapter_url = decode_ref(chapter_ref)
        urls = self._listen_images(chapter_url)
        referer = self.CONFIG["image_referer"]
        images = [ImageRef(
            url=url, referer=referer, kind="http",
            source_urls={"chapter_url": chapter_url, "image_url": url},
        ) for url in urls]
        return ChapterImages(
            site_id=self._site_id(), chapter_ref=chapter_ref, images=images,
            total=len(images), preview_supported=False,
            reason="live chapter image bytes were not verified; download path retained",
            source_urls={"chapter_url": chapter_url},
        )

    def search_comic(self, comic_name, comic_id=None):
        del comic_name, comic_id
        raise NotSupportedError("search")

    def get_chapter_count(self, target_comic_tab):
        return len(target_comic_tab.eles(self.locators["chapter_list"]))

    def get_chapter_image_urls(self, chapter_tab, chapter_num, timeout=10):
        try:
            packet = chapter_tab.listen.wait(timeout=timeout)
            return self._get_packet_images(packet, getattr(chapter_tab, "url", self.SITE_URL))
        except (BrowseError, TimeoutError, TypeError, ValueError, AttributeError, KeyError):
            return []

    def collect_chapter_images(self, chapter_info, timeout=15):
        chapter_num = chapter_info["chapter_num"]
        chapter_url = chapter_info["url"]
        main_tab = chapter_info["main_tab"]
        chapter_tab = None
        urls = []
        try:
            chapter_tab = main_tab.new_tab(chapter_url)
            chapter_tab.listen.start("getPics")
            time.sleep(0.5)
            chapter_tab.refresh()
            urls = self.get_chapter_image_urls(chapter_tab, chapter_num, timeout)
        except (TimeoutError, TypeError, ValueError, AttributeError, KeyError):
            urls = []
        finally:
            if chapter_tab is not None:
                try:
                    chapter_tab.listen.stop()
                except (AttributeError, TypeError):
                    pass
                try:
                    chapter_tab.close()
                except (AttributeError, TypeError):
                    pass
        return {"chapter_num": chapter_num, "title": chapter_info.get("title", ""), "herf_list": urls}

    def collect_chapters_images(self, target_comic_tab, chapter_start=1, chapter_end=0, max_threads=5, progress_callback=None):
        chapter_eles = list(reversed(target_comic_tab.eles(self.locators["chapter_list"])))
        total = len(chapter_eles)
        if not total:
            return []
        actual_start = max(chapter_start, 1)
        actual_end = min(chapter_end, total) if chapter_end > 0 else total
        if actual_start > total:
            return []
        results = []
        for index in range(actual_start, actual_end + 1):
            element = chapter_eles[index - 1]
            result = self.collect_chapter_images({
                "chapter_num": index,
                "url": element.attr("href"),
                "title": self._text(getattr(element, "text", "")),
                "main_tab": self.crawler.tab,
            })
            results.append(result)
            if progress_callback:
                progress_callback()
        return results
