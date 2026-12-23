# -*- coding: utf-8 -*-
# 登录要求：需要登录（部分章节为会员专享）
# Cookie 支持：支持，用户可在诊断页填写 Cookie
# 登录说明：免费章节可直接浏览、搜索与下载；会员专享章节需登录并填写 Cookie
"""喜漫漫画（咕咚漫画 kutoon.com，原 favcomic 新域名）HTTP 爬虫。

- 页面与分类全部为服务端渲染，使用 requests 直接抓取。
- 封面/章节图使用 AES-CBC（前 16 字节 IV）；章节图的作品密钥由页面
  `.comic_chapter_box[data-k]` 经固定 wrapKey 解包得到，再用于解密图片。
"""
import base64
import re
from urllib.parse import quote, urljoin, urlparse

import requests
from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad
from lxml import html as lxml_html

from server.category_parser import parse_category_cards
from server.models import (ChapterImages, ChapterRef, ComicDetail, ComicSummary,
                           HomeFeed, HomeItem, HomeSection, ImageRef, PageResult)
from server.plugin_base import AuthRequiredError, BrowseError, SitePlugin
from server.refs import decode_ref, encode_ref

BASE64_KEY = "NlgrYjYuRT5ic1hifSs9Tg=="
WRAP_KEY_B64 = "TEFXZDZLUGdDek90anhHTg=="
_BASE_DECRYPT = {"mode": "aes_cbc", "base64_key": BASE64_KEY, "convert": "jpeg", "ext": "jpg"}

# 站点登录标注：REQUIRES_LOGIN=True；SUPPORTS_COOKIE_INPUT=True；免费章节可浏览与下载；会员专享章节需登录并填写 Cookie

class FavcomicCrawler(SitePlugin):
    """喜漫漫画 / 咕咚漫画（https://www.kutoon.com/）"""

    SITE_NAME = "喜漫漫画"
    SITE_URL = "https://www.kutoon.com/"
    REQUIRES_LOGIN = True
    SUPPORTS_COOKIE_INPUT = True
    # 登录说明：免费章节可直接浏览、搜索与下载；会员专享章节需登录并填写 Cookie
    LOGIN_NOTE = "免费章节可直接浏览、搜索与下载；会员专享章节需登录并填写 Cookie"
    NEEDS_BROWSER = False
    HOME_MODE = "recommendations"
    HEALTH_PROBE_KEYWORD = "斗破苍穹"

    CATEGORIES = [
        {"id": "lianai", "name": "恋爱", "url": "https://www.kutoon.com/category/girls/romance"},
        {"id": "hougong", "name": "后宫", "url": "https://www.kutoon.com/category/boys/harem"},
        {"id": "yishijie", "name": "异世界", "url": "https://www.kutoon.com/category/boys/isekai"},
        {"id": "xiaoyuan", "name": "校园", "url": "https://www.kutoon.com/category/girls/school"},
        {"id": "qihuan", "name": "奇幻", "url": "https://www.kutoon.com/category/boys/fantasy"},
        {"id": "baihe", "name": "百合", "url": "https://www.kutoon.com/category/girls/yuri"},
        {"id": "gufeng", "name": "古风", "url": "https://www.kutoon.com/category/girls/gufeng"},
        {"id": "tl", "name": "TL", "url": "https://www.kutoon.com/category/girls/tl"},
        {"id": "bl", "name": "BL", "url": "https://www.kutoon.com/category/girls/bl"},
        {"id": "shaonan", "name": "少男漫画", "url": "https://www.kutoon.com/category/boys"},
        {"id": "shaonv", "name": "少女漫画", "url": "https://www.kutoon.com/category/girls"},
        {"id": "hanguo", "name": "韩国漫画", "url": "https://www.kutoon.com/category/korea"},
    ]
    CATEGORY_CONFIG = {
        "mode": "http",
        "link_contains": ["/comic/"],
        "link_regex": r"/comic/[^/?#]+/?$",
        "require_cover": True,
        "image_referer": SITE_URL,
        "decrypt": _BASE_DECRYPT,
        "scroll_times": 0,
    }
    _CARD_CONFIG = {
        "link_contains": ["/comic/"],
        "link_regex": r"/comic/[^/?#]+/?$",
        "require_cover": True,
        "max_items": 120,
    }
    CONFIG = {
        "site_id": "favcomic_crawler",
        "site_url": SITE_URL,
        "locators": {
            "cover_image": "xpath://img[contains(@class,'cm_cover')]",
            "chapter_item": "xpath://a[contains(@class,'ep')]",
            "chapter_image": "xpath://div[contains(@class,'reader')]//img",
        },
        "image_attr": "data-src",
        "chapter_group_size": None,
        "image_referer": SITE_URL,
        "browse": {"site_id": "favcomic_crawler"},
    }
    HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }

    def __init__(self, crawler):
        super().__init__(crawler)
        self._session = requests.Session()
        self._session.headers.update(self.HEADERS)
        self._key_cache = {}

    # ------------------------------------------------------------------ fetch/parse
    def _cookie_value(self):
        return getattr(self.ctx, "cookie_str", None) or getattr(self.crawler, "cookie_str", None)

    def _fetch(self, url):
        try:
            headers = {"Referer": self.SITE_URL}
            cookie = self._cookie_value()
            if cookie:
                headers["Cookie"] = cookie
            response = self._session.get(url, timeout=25, headers=headers)
            response.raise_for_status()
            response.encoding = response.encoding or "utf-8"
            return response.text
        except requests.RequestException as exc:
            raise BrowseError("UPSTREAM", "喜漫漫画请求失败: %s" % exc) from exc

    @staticmethod
    def _document(source):
        return lxml_html.fromstring(str(source or "<html></html>"))

    @staticmethod
    def _text(node):
        return " ".join(node.text_content().split()) if node is not None else ""

    def _detail_url(self, value):
        raw = decode_ref(value) if "://" not in value and not value.startswith("/comic/") else value
        return urljoin(self.SITE_URL, raw)

    def _unwrap_key(self, wrapped_b64):
        if wrapped_b64 in self._key_cache:
            return self._key_cache[wrapped_b64]
        try:
            wrapped = base64.b64decode(wrapped_b64)
            wrap_key = base64.b64decode(WRAP_KEY_B64)
            wrap_iv = wrapped[:16]
            ciphertext = wrapped[16:]
            key = unpad(AES.new(wrap_key, AES.MODE_CBC, wrap_iv).decrypt(ciphertext), AES.block_size)
            if len(key) != 16:
                raise ValueError("bad wrapped key length")
        except Exception as exc:
            raise BrowseError("DECRYPT_KEY", "章节图片密钥解析失败: %s" % exc) from exc
        self._key_cache[wrapped_b64] = key
        return key

    def _chapter_decrypt(self, doc):
        values = doc.xpath("//*[@data-k]/@data-k")
        if not values:
            return dict(_BASE_DECRYPT)
        key = self._unwrap_key(values[0])
        return {"mode": "aes_cbc", "base64_key": base64.b64encode(key).decode("ascii"),
                "convert": "jpeg", "ext": "jpg"}

    def _image_ref(self, url, decrypt):
        return ImageRef(url=url, referer=self.SITE_URL, kind="http", decrypt=decrypt)

    def _items_from_cards(self, cards, page_url):
        items = []
        for card in cards:
            url = card["url"]
            cover_url = card.get("cover_url") or ""
            items.append(HomeItem(
                title=card["title"], comic_ref=encode_ref(url), detail_url=url,
                cover=self._image_ref(cover_url, dict(_BASE_DECRYPT)) if cover_url else None,
                cover_url=cover_url,
                source_urls={"home_url": page_url, "detail_url": url, "cover_url": cover_url},
            ))
        return items

    # ------------------------------------------------------------------ contracts
    def get_home_feed(self, page=1):
        url = self.SITE_URL
        html = self._fetch(url)
        cards = parse_category_cards(html, url, self._CARD_CONFIG)
        items = self._items_from_cards(cards, url)
        section = HomeSection(id="recommendations", title="推荐", layout="grid", items=items,
                              section_url=url, source_urls={"home_url": url})
        return HomeFeed(site_id=self._site_id(), home_url=url, status="ok" if items else "search_only",
                        sections=[section] if items else [], source_urls={"home_url": url})

    def search_comics(self, keyword, page=1):
        url = "https://www.kutoon.com/search?keyword=%s" % quote(str(keyword or ""))
        html = self._fetch(url)
        cards = parse_category_cards(html, url, self._CARD_CONFIG)
        items = []
        for card in cards:
            cover_url = card.get("cover_url") or ""
            items.append(ComicSummary(
                site_id=self._site_id(), comic_ref=encode_ref(card["url"]), title=card["title"],
                cover=self._image_ref(cover_url, dict(_BASE_DECRYPT)) if cover_url else None,
                cover_url=cover_url, detail_url=card["url"],
                source_urls={"search_url": url, "detail_url": card["url"], "cover_url": cover_url},
            ))
        return PageResult(site_id=self._site_id(), items=items, page=page, has_more=False,
                          source_url=url, source_urls={"search_url": url})

    def get_comic_detail(self, comic_ref):
        detail_url = self._detail_url(comic_ref)
        html = self._fetch(detail_url)
        doc = self._document(html)
        title = self._text((doc.xpath("//h1") or [None])[0])
        if not title:
            title = (doc.xpath("//meta[@property='og:title']/@content") or [""])[0].strip()
        cover_nodes = doc.xpath("//img[contains(@class,'cm_cover')]/@data-src")
        if not cover_nodes:
            cover_nodes = doc.xpath("//img[contains(@class,'encrypted-image')]/@data-src[contains(.,'/image/cover/')]")
        if not cover_nodes:
            cover_nodes = doc.xpath("//meta[@property='og:image']/@content")
        cover_url = urljoin(self.SITE_URL, cover_nodes[0]) if cover_nodes else ""
        description = (doc.xpath("//meta[@property='og:description']/@content | //meta[@name='description']/@content") or [""])[0].strip()
        tags = []
        for node in doc.xpath("//a[contains(@class,'tag')] | //span[contains(@class,'tag')]"):
            text = self._text(node)
            if text and text not in tags:
                tags.append(text)
        chapters = []
        seen = set()
        index_from_slug = detail_url.rstrip("/").rsplit("/", 1)[-1]
        anchors = doc.xpath("//a[contains(@class,'ep')][@href]")
        # Logged-in members see "尊享特权" instead of "0.8 K币"; in that state
        # "会员专享" chapters are already unlocked and must not be marked locked.
        member_access = bool(self._cookie_value()) and any("尊享特权" in self._text(a) for a in anchors)
        for anchor in anchors:
            href = anchor.get("href") or ""
            match = re.search(r"/comic/" + re.escape(index_from_slug) + r"/(\d+)(?:/)?$", href)
            if not match:
                match = re.search(r"/comic/[^/]+/(\d+)(?:/)?$", href)
            if not match:
                continue
            chapter_url = urljoin(detail_url, href)
            if chapter_url in seen:
                continue
            seen.add(chapter_url)
            index = int(match.group(1))
            raw_text = self._text(anchor)
            locked = bool(re.search(r"会员专享|K币|付费|VIP|锁定", raw_text))
            if member_access and "会员专享" in raw_text and "K币" not in raw_text:
                locked = False
            title_nodes = anchor.xpath('.//*[contains(concat(" ", normalize-space(@class), " "), " tx ")]//b//text()')
            cleaned = " ".join(str(title_nodes[0]).split()) if title_nodes else re.sub(r"^\d+\s*", "", raw_text)
            cleaned = re.sub(r"\d{4}-\d{2}-\d{2}.*$", "", cleaned).strip(" ·-")
            cleaned = re.sub(r"\s*(?:会员专享|免费|K币|尊享特权|上次读到这里|继续阅读|\d+(?:\.\d+)?\s*K币).*$", "", cleaned).strip(" ·-")
            if not cleaned:
                cleaned = "第%d话" % index
            chapters.append(ChapterRef(
                chapter_ref=encode_ref(chapter_url), index=index, title=cleaned, url=chapter_url,
                locked=locked, source_urls={"detail_url": detail_url, "chapter_url": chapter_url},
            ))
        chapters.sort(key=lambda item: item.index)
        return ComicDetail(
            site_id=self._site_id(), comic_ref=encode_ref(detail_url), title=title,
            cover=self._image_ref(cover_url, dict(_BASE_DECRYPT)) if cover_url else None,
            cover_url=cover_url, detail_url=detail_url, description=description,
            tags=tags, chapters=chapters, preview_supported=True,
            source_urls={"detail_url": detail_url, "cover_url": cover_url},
        )

    def get_chapter_images(self, chapter_ref):
        chapter_url = self._detail_url(chapter_ref)
        html = self._fetch(chapter_url)
        doc = self._document(html)
        if doc.xpath("//*[contains(@class,'paycard')]") or "试看结束" in (html or ""):
            raise AuthRequiredError("该章节需要有效会员 Cookie 才能下载完整图片，请先登录并更新 Cookie")
        decrypt = self._chapter_decrypt(doc)
        urls = doc.xpath("//div[contains(@class,'reader')]//img/@data-src")
        if not urls:
            urls = [url for url in doc.xpath("//img/@data-src") if "/image/comic/" in (url or "")]
        cleaned = []
        for value in urls:
            url = urljoin(chapter_url, str(value or "").strip())
            if url and urlparse(url).scheme in ("http", "https") and url not in cleaned and "placeholder" not in url.lower():
                cleaned.append(url)
        if not cleaned:
            raise BrowseError("NO_IMAGES", "喜漫漫画章节没有可用图片")
        images = [self._image_ref(url, dict(decrypt)) for url in cleaned]
        return ChapterImages(site_id=self._site_id(), chapter_ref=chapter_ref, images=images,
                             total=len(images), preview_supported=True,
                             source_urls={"chapter_url": chapter_url, "image_urls": cleaned})

    def build_download_plan(self, comic, chapters, progress_cb=None):
        plans = []
        total = len(chapters)
        for done, chapter in enumerate(chapters, 1):
            images = self.get_chapter_images(chapter.chapter_ref)
            hrefs = [image.url for image in images.images]
            decrypt_map = {image.url: image.decrypt for image in images.images if image.decrypt}
            plans.append({"chapter_num": chapter.index, "title": chapter.title, "herf_list": hrefs,
                          "url": chapter.url, "index": chapter.index, "decrypt_map": decrypt_map})
            if progress_cb is not None:
                progress_cb(done, total)
        return plans
