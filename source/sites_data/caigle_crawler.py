# -*- coding: utf-8 -*-
# 登录要求：无需登录
# Cookie 支持：不需要 Cookie
# 登录说明：免登录即可浏览、搜索、读取公开章节；无需填写 Cookie
"""
拷贝漫画（caigle.org）爬虫 —— 混合方案（浏览器取章节列表 + requests 收集图片）

站点结构（2026-08 探查确认，MCCMS 系统 / baozi_pc 模板）：
- 搜索页  GET /search/{关键词}.html → SSR 明文，结果在 a.comics-card__poster
  （href=/books/{id}.html，title=漫画名，src=封面图，另含 amp-img）
- 详情页  /books/{id}.html → SSR 有 h1 标题、封面（img[src*=zzxxv]）
  但**章节列表由 Vue 组件 JS 动态加载**（SSR 仅含最新1章+阅读按钮），
  必须浏览器渲染后取 a.comics-chapters__item
- 详情页 SSR 同时含“最新章节”快捷区和“章节目录”完整列表，两者都会使用
  a.comics-chapters__item。只解析章节目录容器 `div.switch-books.list`，
  忽略“最新章节”区域；章节目录按从旧到新排列，按 href 去重并保持目录顺序
- 章节阅读页  /chook/{cid} → 图片**SSR 明文**在 img.lazy-read 的 data-original
  （完整 CDN URL，如 http://f2-img.534zm.com/colafm/.../xxx.webp），
  带 Referer 可直连下载，无需解密、无需浏览器渲染
- 图片防盗链：CDN 需 Referer（CONFIG['image_referer']）

方案：
- search_comic：浏览器打开详情页（渲染章节列表），返回 ChromiumTab（框架契约）
- get_chapter_count / _get_chapter_urls_from_page：从渲染后 DOM 用 xpath 取章节链接
- 图片收集：requests 直抓章节页 SSR 的 data-original（快，免浏览器）
"""
import time
import threading
from urllib.parse import quote, urljoin

import requests
from lxml import etree

from server.browse_engine import BrowseError
from server.models import (ChapterImages, ChapterRef, ComicDetail, ComicSummary,
                           HomeFeed, HomeItem, HomeSection, ImageRef, PageResult)
from server.plugin_base import SitePlugin
from server.refs import decode_ref, encode_ref
from utils import is_normal_url

# 站点登录标注：REQUIRES_LOGIN=False；SUPPORTS_COOKIE_INPUT=False；免登录可用；公开章节可直接浏览、搜索与下载，无需填写 Cookie

# 只取“章节目录”完整列表，避免把上方“最新章节”快捷区混入章节顺序。
CHAPTER_CATALOG_XPATH = '//div[contains(@class, "switch-books") and contains(@class, "list")]//a[contains(@class, "comics-chapters__item")]'

class CaigleCrawler(SitePlugin):
    """拷贝漫画爬虫 (https://www.caigle.org/)"""

    # ========== 元数据 ==========
    SITE_NAME = '拷贝漫画'
    SITE_URL = 'https://www.caigle.org/category/'

    CATEGORIES = [
        {'id': 'qihuan', 'name': '奇幻', 'url': 'https://www.caigle.org/category/tags/999'},
        {'id': 'rexue', 'name': '热血', 'url': 'https://www.caigle.org/category/tags/1000'},
        {'id': 'xuanhuan', 'name': '玄幻', 'url': 'https://www.caigle.org/category/tags/1001'},
        {'id': 'chuanyue', 'name': '穿越', 'url': 'https://www.caigle.org/category/tags/1002'},
        {'id': 'shaonian', 'name': '少年', 'url': 'https://www.caigle.org/category/tags/1003'},
        {'id': 'xiuxian', 'name': '修仙', 'url': 'https://www.caigle.org/category/tags/1004'},
        {'id': 'maoxian', 'name': '冒险', 'url': 'https://www.caigle.org/category/tags/1008'},
        {'id': 'gufeng', 'name': '古风', 'url': 'https://www.caigle.org/category/tags/1011'},
        {'id': 'zhandou', 'name': '战斗', 'url': 'https://www.caigle.org/category/tags/1012'},
        {'id': 'wuxia', 'name': '武侠', 'url': 'https://www.caigle.org/category/tags/1013'},
        {'id': 'youxi', 'name': '游戏竞技', 'url': 'https://www.caigle.org/category/tags/1015'},
        {'id': 'richang', 'name': '日常', 'url': 'https://www.caigle.org/category/tags/1016'},
        {'id': 'chunai', 'name': '纯爱', 'url': 'https://www.caigle.org/category/tags/1018'},
        {'id': 'kehuan', 'name': '科幻', 'url': 'https://www.caigle.org/category/tags/1022'},
        {'id': 'xuanyi', 'name': '悬疑', 'url': 'https://www.caigle.org/category/tags/1027'},
        {'id': 'tuili', 'name': '推理', 'url': 'https://www.caigle.org/category/tags/1028'},
        {'id': 'lianai', 'name': '恋爱', 'url': 'https://www.caigle.org/category/tags/1031'},
        {'id': 'gaoxiao', 'name': '搞笑', 'url': 'https://www.caigle.org/category/tags/996'},
        {'id': 'juqing', 'name': '剧情', 'url': 'https://www.caigle.org/category/tags/998'},
    ]
    CATEGORY_CONFIG = {'mode': 'http', 'link_contains': ['/books/'], 'wait_xpath': '//a[contains(@class,"comics-card__poster")]', 'scroll_times': 1}
    REQUIRES_LOGIN = False
    SUPPORTS_COOKIE_INPUT = False
    # 登录说明：免登录可用；公开章节可直接浏览、搜索与下载，无需填写 Cookie
    LOGIN_NOTE = "免登录可用；公开章节可直接浏览、搜索与下载，无需填写 Cookie"
    NEEDS_BROWSER = False
    HOME_MODE = 'recommendations'
    HEALTH_PROBE_KEYWORD = '斗破苍穹'
    FETCH_ATTEMPTS = 3
    FETCH_TIMEOUT = 15
    FETCH_RETRY_DELAY = 0.5

    # ========== 配置 ==========
    CONFIG = {
        'site_url': 'https://www.caigle.org/',
        'locators': {
            'search_result': 'xpath://a[contains(@class, "comics-card__poster")]',
            'cover_image': 'xpath://img[contains(@src, "zzxxv")]',
            'all_chapters_btn': 'xpath:' + CHAPTER_CATALOG_XPATH,
            'chapter_item': 'xpath:' + CHAPTER_CATALOG_XPATH,
            'chapter_image': 'xpath://img[contains(@class, "lazy-read")]',
        },
        'image_attr': 'data-original',
        'chapter_group_size': None,
        # 图片 CDN 防盗链：下载时自动带 Referer
        'image_referer': 'https://www.caigle.org/',
        'site_id': 'caigle',
    }

    HEADERS = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36',
        'Accept-Encoding': 'gzip, deflate',
    }

    def __init__(self, crawler):
        super().__init__(crawler)
        self._session = requests.Session()
        self._session.headers.update(self.HEADERS)
        self._cover_cache = {}

    @staticmethod
    def _absolute(base, href):
        return urljoin(base, (href or '').strip())

    @staticmethod
    def _text(node):
        if hasattr(node, 'text_content'):
            value = node.text_content()
        elif hasattr(node, 'itertext'):
            value = ''.join(node.itertext())
        else:
            value = str(node if node is not None else '')
        return ' '.join(value.split())

    def _fetch_page(self, url, mode='http', wait_xpath=None, timeout=15):
        """请求页面；兼容旧测试 context（fetch_html 不接受 timeout 参数）。"""
        try:
            return self.ctx.fetch_html(url, mode=mode, wait_xpath=wait_xpath, timeout=timeout)
        except TypeError:
            return self.ctx.fetch_html(url, mode=mode, wait_xpath=wait_xpath)

    def _fetch_tree(self, url, mode='http', wait_xpath=None):
        last_error = None
        for attempt in range(self.FETCH_ATTEMPTS):
            try:
                if attempt == self.FETCH_ATTEMPTS - 1:
                    # 同一连接重试仍失败时，使用独立 requests 会话再试一次。
                    content = self._fetch(url, retries=1, timeout=self.FETCH_TIMEOUT)
                else:
                    content = self._fetch_page(url, mode=mode, wait_xpath=wait_xpath,
                                               timeout=self.FETCH_TIMEOUT)
            except Exception as exc:
                last_error = exc
                if attempt + 1 < self.FETCH_ATTEMPTS:
                    time.sleep(self.FETCH_RETRY_DELAY * (attempt + 1))
                continue
            if isinstance(content, bytes):
                content = content.decode('utf-8', errors='replace')
            tree = etree.HTML(str(content))
            if tree is None:
                raise BrowseError('PARSE_EMPTY', '页面没有可解析的 HTML')
            return tree
        raise BrowseError('FETCH_FAILED', '页面加载超时，请检查网络或稍后重试') from last_error

    def _card_values(self, tree, source_url):
        seen = set()
        items = []
        for anchor in tree.xpath('//a[contains(@class, "comics-card__poster")]'):
            href = self._absolute(source_url, anchor.get('href'))
            if not href or href in seen:
                continue
            seen.add(href)
            title = anchor.get('title') or anchor.get('alt') or self._text(anchor)
            image = anchor.xpath('.//img[@src]/@src') or anchor.xpath('.//amp-img[@src]/@src')
            cover_url = self._absolute(source_url, image[0]) if image else ''
            comic_ref = encode_ref(href)
            self._cover_cache[href] = cover_url
            items.append((title, comic_ref, href, cover_url))
        return items

    def get_home_feed(self, page=1):
        """Parse the SSR category cards into one deduplicated recommendation grid."""
        url = self.SITE_URL
        tree = self._fetch_tree(url)
        cards = self._card_values(tree, url)
        items = [HomeItem(title=title, comic_ref=ref, detail_url=detail,
                          cover=ImageRef(url=cover) if cover else None,
                          cover_url=cover,
                          source_urls={'home_url': url, 'detail_url': detail,
                                       'cover_url': cover})
                 for title, ref, detail, cover in cards]
        if not items:
            raise BrowseError('PARSE_EMPTY', '首页没有推荐漫画')
        section = HomeSection(id='recommendations', title='推荐', layout='grid',
                              items=items, source_urls={'home_url': url})
        return HomeFeed(site_id=self.CONFIG['site_id'], home_url=url, status='ok',
                        sections=[section], source_urls={'home_url': url})

    def search_comics(self, keyword, page=1):
        """Parse every SSR search result; caigle has no supported page parameter."""
        url = 'https://www.caigle.org/search/{}.html'.format(quote(keyword))
        tree = self._fetch_tree(url)
        cards = self._card_values(tree, url)
        items = [ComicSummary(site_id=self.CONFIG['site_id'], title=title,
                              comic_ref=ref, detail_url=detail,
                              cover=ImageRef(url=cover) if cover else None,
                              cover_url=cover,
                              source_urls={'search_url': url, 'detail_url': detail,
                                           'cover_url': cover})
                 for title, ref, detail, cover in cards]
        if not items:
            raise BrowseError('PARSE_EMPTY', '搜索没有结果')
        return PageResult(site_id=self.CONFIG['site_id'], items=items, page=page,
                          has_more=False, source_url=url,
                          source_urls={'search_url': url})

    def _chapter_refs(self, tree, detail_url):
        seen = set()
        values = []
        # 只读取“章节目录”容器；页面中的“最新章节”快捷区不参与解析。
        for node in tree.xpath(CHAPTER_CATALOG_XPATH):
            href = self._absolute(detail_url, node.get('href'))
            if not href or href in seen:
                continue
            seen.add(href)
            values.append((href, self._best_title(node.get('title'), self._text(node))))
        return [ChapterRef(chapter_ref=encode_ref(url), index=index, title=title or '第{}章'.format(index),
                           url=url, source_urls={'detail_url': detail_url, 'chapter_url': url})
                for index, (url, title) in enumerate(values, 1)]

    def get_comic_detail(self, comic_ref):
        """Read metadata from SSR and chapters from the browser-rendered detail page."""
        detail_url = decode_ref(comic_ref)
        if not detail_url.startswith('http'):
            detail_url = 'https://www.caigle.org/books/{}.html'.format(detail_url)
        http_tree = self._fetch_tree(detail_url)
        title_nodes = http_tree.xpath('//h1')
        title = self._text(title_nodes[0]) if title_nodes else ''
        cover_nodes = http_tree.xpath('//img[contains(@src, "zzxxv")]')
        cover_url = self._absolute(detail_url, cover_nodes[0].get('src')) if cover_nodes else self._cover_cache.get(detail_url, '')
        author_nodes = http_tree.xpath('//*[contains(@class, "author")]')
        desc_nodes = http_tree.xpath('//*[contains(@class, "description") or contains(@class, "desc")]')
        tags = [self._text(node) for node in http_tree.xpath('//*[contains(@class, "tag")]') if self._text(node)]
        browser_tree = self._fetch_tree(detail_url, mode='http',
                                        wait_xpath='//a[contains(@class, "comics-chapters__item")]')
        chapters = self._chapter_refs(browser_tree, detail_url)
        if not chapters:
            raise BrowseError('PARSE_EMPTY', '详情页没有章节')
        return ComicDetail(site_id=self.CONFIG['site_id'], comic_ref=comic_ref, title=title,
                           cover=ImageRef(url=cover_url) if cover_url else None,
                           cover_url=cover_url, detail_url=detail_url,
                           author=self._text(author_nodes[0]) if author_nodes else '',
                           description=self._text(desc_nodes[0]) if desc_nodes else '',
                           tags=tags, chapters=chapters,
                           source_urls={'detail_url': detail_url, 'cover_url': cover_url})

    def list_chapters(self, comic_ref):
        return self.get_comic_detail(comic_ref).chapters

    def get_chapter_images(self, chapter_ref):
        """Return SSR reader images; empty unpublished chapters remain previewable with a reason."""
        chapter_url = decode_ref(chapter_ref)
        tree = self._fetch_tree(chapter_url)
        urls = []
        for src in tree.xpath('//img[contains(@class, "lazy-read")]/@data-original'):
            absolute = self._absolute(chapter_url, src)
            if is_normal_url(absolute) and absolute not in urls:
                urls.append(absolute)
        images = [ImageRef(url=url, referer=self.CONFIG['image_referer'], kind='http',
                           source_urls={'chapter_url': chapter_url, 'image_url': url})
                  for url in urls]
        return ChapterImages(site_id=self.CONFIG['site_id'], chapter_ref=chapter_ref,
                             images=images, total=len(images), preview_supported=True,
                             reason='' if images else '章节尚未发布或没有可用图片',
                             source_urls={'chapter_url': chapter_url})

    # ========== 内部工具 ==========

    def _get_cookie_header(self):
        """从框架取已保存的Cookie字符串"""
        cookie_str = getattr(self.crawler, 'cookie_str', None)
        if cookie_str:
            return {'Cookie': cookie_str}
        return {}

    def _fetch(self, url, retries=3, timeout=20):
        """requests GET（直连优先）"""
        last_err = None
        for attempt in range(retries):
            try:
                headers = dict(self.HEADERS)
                headers.update(self._get_cookie_header())
                resp = self._session.get(url, headers=headers, timeout=timeout)
                if resp.status_code == 200 and len(resp.content) > 1000:
                    return resp.content.decode('utf-8', errors='replace')
                last_err = f'状态码{resp.status_code}'
            except Exception as e:
                last_err = str(e)[:80]
            if attempt < retries - 1:
                time.sleep(1.5)
        raise Exception(f'请求失败 {url}: {last_err}')

    @staticmethod
    def _extract_chook_id(url):
        """从 /chook/{cid} 提取 cid"""
        try:
            return url.rstrip('/').split('/')[-1]
        except Exception:
            return ''

    # ========== 必须实现的方法 ==========

    def search_comic(self, comic_name, comic_id=None):
        """搜索漫画并打开详情页（浏览器渲染章节列表），返回详情页标签页"""
        if comic_id:
            detail_url = f"https://www.caigle.org/books/{comic_id}.html"
            print(f"通过ID打开: {detail_url}")
        else:
            search_url = f"https://www.caigle.org/search/{quote(comic_name)}.html"
            print(f"正在搜索漫画: {comic_name}")
            print(f"搜索URL: {search_url}")

            html = self._fetch(search_url)
            from lxml import etree
            tree = etree.HTML(html)
            result_a = tree.xpath('//a[contains(@class, "comics-card__poster")]')
            if not result_a:
                raise Exception(f"搜索 '{comic_name}' 未找到结果")
            href = result_a[0].get('href')
            if href and not href.startswith('http'):
                href = 'https://www.caigle.org' + href
            print(f"搜索结果: {href}")
            detail_url = href

        # 浏览器打开详情页，等待章节列表 JS 渲染
        target_comic_tab = self.crawler.page.new_tab(detail_url)
        # 等待章节列表加载（懒加载 JS 渲染）
        for _ in range(15):
            try:
                chapters = target_comic_tab.eles(self.locators['chapter_item'], timeout=1)
                if len(chapters) > 3:
                    break
            except Exception:
                pass
            time.sleep(1)
        return target_comic_tab

    def get_chapter_count(self, target_comic_tab):
        """获取章节总数（去重后）"""
        try:
            chapter_eles = target_comic_tab.eles(self.locators['chapter_item'], timeout=10)
            hrefs = set()
            for ele in chapter_eles:
                href = ele.attr('href')
                if href:
                    hrefs.add(href)
            return len(hrefs)
        except Exception as e:
            print(f"获取章节数失败: {e}")
            return 0

    def _get_chapter_urls_from_page(self, target_comic_tab):
        """从章节目录取全部章节链接（去重，保持目录从旧到新顺序）"""
        chapter_urls = []
        try:
            chapter_eles = target_comic_tab.eles(self.locators['chapter_item'], timeout=10)
            seen = set()
            items = []
            for ele in chapter_eles:
                href = ele.attr('href')
                if not href:
                    continue
                if href not in seen:
                    seen.add(href)
                    if not href.startswith('http'):
                        href = 'https://www.caigle.org' + href
                    title = ' '.join((ele.text or '').split())
                    items.append({'url': href, 'title': title, 'cid': self._extract_chook_id(href)})

            for i, item in enumerate(items, 1):
                chapter_urls.append({
                    'num': i,
                    'url': item['url'],
                    'title': item['title'] or f"第{i}章",
                    'cid': item['cid'],
                })
            print(f"获取到 {len(chapter_urls)} 个唯一章节")
        except Exception as e:
            print(f"获取章节URL列表失败: {e}")
        return chapter_urls

    def get_chapter_image_urls(self, chapter_url):
        """requests 直抓章节页 SSR 的 data-original 图片 URL（明文）"""
        herf_list = []
        try:
            html = self._fetch(chapter_url, retries=2)
            from lxml import etree
            tree = etree.HTML(html)
            imgs = tree.xpath('//img[contains(@class, "lazy-read")]/@data-original')
            for src in imgs:
                if src and is_normal_url(src):
                    herf_list.append(src)
            if not herf_list:
                # 回退：任何带 data-original 的图片
                imgs2 = tree.xpath('//img[@data-original]/@data-original')
                herf_list = [s for s in imgs2 if s and is_normal_url(s)]
        except Exception as e:
            print(f"获取章节图片URL失败: {e}")
        return herf_list

    def collect_chapters_images(self, target_comic_tab, chapter_start=1, chapter_end=0,
                                max_threads=3, progress_callback=None):
        """收集指定章节范围内的所有图片URL（requests 多线程）"""
        print(f"设置最大同时收集线程数: {max_threads}")

        chapter_urls = self._get_chapter_urls_from_page(target_comic_tab)
        all_chapters_num = len(chapter_urls)
        print(f"总章节数: {all_chapters_num}")

        if all_chapters_num == 0:
            print("未找到任何章节链接")
            return []

        actual_start = max(chapter_start, 1)
        actual_end = min(chapter_end, all_chapters_num) if chapter_end > 0 else all_chapters_num

        if actual_start > all_chapters_num:
            print(f"起始章节 {actual_start} 超过总章节数 {all_chapters_num}")
            return []

        print(f"将下载第 {actual_start}-{actual_end} 章，共 {actual_end - actual_start + 1} 章")

        all_chapters_data = []
        lock = threading.Lock()
        total = actual_end - actual_start + 1
        done = [0]

        def worker(chapter):
            try:
                urls = self.get_chapter_image_urls(chapter['url'])
                with lock:
                    all_chapters_data.append({
                        'chapter_num': chapter['num'],
                        'title': chapter.get('title', ''),
                        'herf_list': urls,
                        'url': chapter['url'],
                    })
                    done[0] += 1
                    if progress_callback:
                        progress_callback()
                    print(f"[{done[0]}/{total}] 第{chapter['num']}章: {len(urls)}张图片")
            except Exception as e:
                print(f"第{chapter['num']}章收集失败: {e}")
                with lock:
                    all_chapters_data.append({
                        'chapter_num': chapter['num'],
                        'title': chapter.get('title', ''),
                        'herf_list': [],
                        'url': chapter['url'],
                    })
                    done[0] += 1
                    if progress_callback:
                        progress_callback()

        threads = []
        for idx in range(actual_start - 1, actual_end):
            chapter = chapter_urls[idx]
            t = threading.Thread(target=worker, args=(chapter,))
            threads.append(t)
            t.start()
            while len([x for x in threads if x.is_alive()]) >= max_threads:
                time.sleep(0.2)

        for t in threads:
            t.join()

        all_chapters_data.sort(key=lambda x: x['chapter_num'])
        return all_chapters_data

    # ========== 可选重写 ==========

    def get_cover_image(self, target_comic_tab):
        """详情页封面（浏览器渲染后的 img src，明文）"""
        try:
            cover = target_comic_tab.ele(self.locators['cover_image'], timeout=5)
            src = cover.attr('src')
            if src and is_normal_url(src):
                return src
            # 回退 data-src
            src2 = cover.attr('data-src')
            if src2 and is_normal_url(src2):
                return src2
            print(f"封面图片URL: {src or src2}")
            return src or src2 or None
        except Exception as e:
            print(f"获取封面图片失败: {e}")
            return None
