# -*- coding: utf-8 -*-
# 登录要求：无需登录
# Cookie 支持：不需要 Cookie
# 登录说明：免登录即可浏览、搜索；章节图片参数通过 HTTP 页面与本地解密获取，无需登录
import base64
import json
import re
import threading
import time
from urllib.parse import quote_plus, urljoin

from lxml import etree

from server.browse_engine import BrowseError
from server.models import ChapterImages, ChapterRef, ComicDetail, ComicSummary, HomeFeed, HomeItem, HomeSection, ImageRef, PageResult
from server.plugin_base import NotSupportedError, SitePlugin
from server.refs import decode_ref, encode_ref
from utils import is_normal_url

# 站点登录标注：REQUIRES_LOGIN=False；SUPPORTS_COOKIE_INPUT=False；免登录可用；章节图片由页面 JS 解密，无需填写 Cookie

class HaoduomanCrawler(SitePlugin):
    """好多漫爬虫，页面与图片接口均可通过 HTTP 请求获取，图片参数本地解密。"""

    SITE_NAME = '好多漫'
    SITE_URL = 'https://www.haoduoman.com/'

    CATEGORIES = [
        {'id': 'rexue', 'name': '热血', 'url': 'https://www.haoduoman.com/manhua/theme/rexue'},
        {'id': 'xianxia', 'name': '仙侠', 'url': 'https://www.haoduoman.com/manhua/theme/xianxia'},
        {'id': 'xuanhuan', 'name': '玄幻', 'url': 'https://www.haoduoman.com/manhua/theme/xuanhuan'},
        {'id': 'dushi', 'name': '都市', 'url': 'https://www.haoduoman.com/manhua/theme/dushi'},
        {'id': 'maoxian', 'name': '冒险', 'url': 'https://www.haoduoman.com/manhua/theme/maoxian'},
        {'id': 'wuxia', 'name': '武侠', 'url': 'https://www.haoduoman.com/manhua/theme/wuxia'},
        {'id': 'gedou', 'name': '格斗', 'url': 'https://www.haoduoman.com/manhua/theme/gedou'},
        {'id': 'kehuan', 'name': '科幻', 'url': 'https://www.haoduoman.com/manhua/theme/kehuan'},
        {'id': 'yineng', 'name': '异能', 'url': 'https://www.haoduoman.com/manhua/theme/yineng'},
        {'id': 'chongsheng', 'name': '重生', 'url': 'https://www.haoduoman.com/manhua/theme/chongsheng'},
        {'id': 'tuili', 'name': '推理', 'url': 'https://www.haoduoman.com/manhua/theme/tuili'},
        {'id': 'xuanyi', 'name': '悬疑', 'url': 'https://www.haoduoman.com/manhua/theme/xuanyi'},
        {'id': 'jingji', 'name': '竞技', 'url': 'https://www.haoduoman.com/manhua/theme/jingji'},
        {'id': 'gaoxiao', 'name': '搞笑', 'url': 'https://www.haoduoman.com/manhua/theme/gaoxiao'},
        {'id': 'kongbu', 'name': '恐怖', 'url': 'https://www.haoduoman.com/manhua/theme/kongbu'},
        {'id': 'shenghuo', 'name': '生活', 'url': 'https://www.haoduoman.com/manhua/theme/shenghuo'},
        {'id': 'xiaoyuan', 'name': '校园', 'url': 'https://www.haoduoman.com/manhua/theme/xiaoyuan'},
        {'id': 'lianai', 'name': '恋爱', 'url': 'https://www.haoduoman.com/manhua/theme/lianai'},
        {'id': 'guonei', 'name': '国内', 'url': 'https://www.haoduoman.com/manhua/area/guonei'},
        {'id': 'riben', 'name': '日本', 'url': 'https://www.haoduoman.com/manhua/area/riben'},
        {'id': 'hanguo', 'name': '韩国', 'url': 'https://www.haoduoman.com/manhua/area/hanguo'},
        {'id': 'oumei', 'name': '欧美', 'url': 'https://www.haoduoman.com/manhua/area/oumei'},
    ]
    CATEGORY_CONFIG = {'mode': 'http', 'link_contains': ['/manhua/'], 'link_regex': r'/manhua/\d+/?$', 'exclude_contains': ['/manhua/theme/', '/manhua/area/', '/manhua/search'], 'scroll_times': 1}
    REQUIRES_LOGIN = False
    SUPPORTS_COOKIE_INPUT = False
    # 登录说明：免登录可用；章节图片由页面 JS 解密，无需填写 Cookie
    LOGIN_NOTE = "免登录可用"
    # 图片接口参数可在本地解密，浏览与下载无需浏览器。
    NEEDS_BROWSER = False
    HEALTH_PROBE_KEYWORD = '斗破苍穹'
    HOME_MODE = 'recommendations'

    CONFIG = {
        'site_id': 'haoduoman_crawler',
        'site_url': 'https://www.haoduoman.com/',
        'locators': {
            'search_input': 'xpath:/html/body/header/div[2]/div/div[2]/div/form/div/p[1]/input',
            'search_button': 'xpath:/html/body/header/div[2]/div/div[2]/div/form/div/p[2]/button',
            'search_result': 'xpath:/html/body/main/div/div[2]/div/div[1]/div/div/div[2]/a',
            'cover_image': 'xpath://div[contains(@class, "metas-image")]//img',
            'chapter_list': 'xpath://ul[contains(@class, "comic-chapters")]/li',
            'chapter_link': 'xpath://ul[contains(@class, "comic-chapters")]/li[num]/a',
        },
        'image_attr': 'data-original',
        'image_referer': 'https://www.haoduoman.com/',
        'chapter_group_size': None,
    }

    _CHAPTER_IMAGES_JS = """
    if (typeof params === 'object' && params && Array.isArray(params.chapter_images)) {
        var host = (params.images_hosts && params.images_hosts[0]) || '';
        return params.chapter_images.map(function(p) {
            return /^https?:\\/\\//i.test(p) ? p : host + p;
        });
    }
    return null;
    """

    def __init__(self, crawler):
        super().__init__(crawler)
        self.locators = crawler.locators
        self.image_attr = crawler.image_attr

    @staticmethod
    def _text(node):
        return ' '.join((''.join(node.itertext()) if hasattr(node, 'itertext') else str(node or '')).split())

    @staticmethod
    def _tree(content):
        tree = etree.HTML(content.decode('utf-8', 'replace') if isinstance(content, bytes) else str(content))
        if tree is None:
            raise BrowseError('PARSE_EMPTY', '页面没有可解析的 HTML')
        return tree

    @staticmethod
    def _url(base, href):
        return urljoin(base, (href or '').strip())

    def _tab(self):
        tab = getattr(self.ctx, 'tab', None)
        if tab is None:
            tab = getattr(self.crawler, 'tab', None)
        if tab is None:
            raise NotSupportedError('browser')
        return tab

    def _cover_usable(self, candidate):
        if not candidate or not is_normal_url(candidate):
            return False
        lowered = candidate.lower()
        blocked = ('logo', '/static/img/', '234x60', 'banner', 'advert', 'qrcode', 'avatar', 'default')
        return not any(token in lowered for token in blocked)

    def _cards(self, tree, source_url, require_cover=True):
        cards = []
        seen = set()
        for anchor in tree.xpath('//a[contains(@href, "/manhua/")]'):
            href = self._url(source_url, anchor.get('href'))
            path = href.split('?', 1)[0].split('#', 1)[0]
            if not re.search(r'/manhua/[^/]+/?$', path) or '/manhua/theme' in path or '/manhua/area' in path:
                continue
            values = []
            for value in anchor.xpath('.//img/@src | .//img/@data-original | .//img/@data-src | .//*[@data-original]/@data-original | .//*[@data-src]/@data-src | .//*[@data-bg]/@data-bg'):
                if value and value not in values:
                    values.append(value)
            for attr in ('data-original', 'data-src', 'data-bg'):
                value = anchor.get(attr)
                if value and value not in values:
                    values.append(value)
            cover = ''
            for value in values:
                candidate = self._url(source_url, value)
                if self._cover_usable(candidate):
                    cover = candidate
                    break
            if href in seen:
                continue
            if require_cover and not cover:
                continue
            title = self._text(anchor.get('title') or anchor.get('alt'))
            if not title:
                image_alts = anchor.xpath('.//img/@alt')
                title = next((self._text(value) for value in image_alts if self._text(value)), '')
            if not title:
                name_nodes = anchor.xpath('.//*[contains(@class, "name")]')
                if name_nodes:
                    title = self._text(name_nodes[0])
            if not title:
                title = self._text(anchor)
            if not title:
                continue
            seen.add(href)
            cards.append((title, href, cover))
        return cards

    def _summaries(self, cards, source_url):
        referer = self.CONFIG.get('image_referer') or self.SITE_URL
        return [ComicSummary(site_id=self.CONFIG['site_id'], title=title, comic_ref=encode_ref(href), detail_url=href,
                             cover=ImageRef(url=cover, referer=referer) if cover else None, cover_url=cover,
                             source_urls={'search_url': source_url, 'detail_url': href, 'cover_url': cover})
                for title, href, cover in cards]

    def get_home_feed(self, page=1):
        """Parse server-rendered homepage cards, falling back to the scrolled browser page."""
        url = self.SITE_URL
        cards = []
        try:
            html = self.ctx.fetch_html(url, mode='http', timeout=20)
            cards = self._cards(self._tree(html), url)
        except Exception:
            cards = []
        if not cards:
            try:
                html = self.ctx.fetch_html(url, mode='browser', scroll_times=4, timeout=30)
                cards = self._cards(self._tree(html), url)
            except Exception:
                cards = []
        if not cards:
            return HomeFeed(site_id=self.CONFIG['site_id'], home_url=url, status='search_only', sections=[], notice='首页推荐懒加载后仍没有可用漫画卡片，请使用站内搜索', source_urls={'home_url': url})
        referer = self.CONFIG.get('image_referer') or self.SITE_URL
        items = [HomeItem(title=title, comic_ref=encode_ref(href), detail_url=href, cover=ImageRef(url=cover, referer=referer), cover_url=cover,
                          source_urls={'home_url': url, 'detail_url': href, 'cover_url': cover})
                 for title, href, cover in cards]
        return HomeFeed(site_id=self.CONFIG['site_id'], home_url=url, status='ok', sections=[HomeSection(id='recommendations', title='推荐', layout='grid', items=items, source_urls={'home_url': url})], source_urls={'home_url': url})

    def search_comics(self, keyword, page=1):
        """Search over HTTP first, then fall back to submitting the real browser form."""
        search_url = 'https://www.haoduoman.com/search?q=' + quote_plus(keyword)
        cards = []
        try:
            html = self.ctx.fetch_html(search_url, mode='http', timeout=20)
            cards = self._cards(self._tree(html), search_url, require_cover=False)
        except Exception:
            cards = []
        if not cards:
            tab = self._tab()
            tab.get(self.SITE_URL)
            input_ele = tab.ele(self.locators['search_input'])
            button = tab.ele(self.locators['search_button'])
            if input_ele is None or button is None or not hasattr(input_ele, 'input') or not hasattr(button, 'click'):
                raise NotSupportedError('search')
            input_ele.input(keyword)
            button.click()
            html = getattr(tab, 'html', '')
            cards = self._cards(self._tree(html), self.SITE_URL, require_cover=False)
        if not cards:
            raise BrowseError('NO_RESULT', '搜索没有结果')
        return PageResult(site_id=self.CONFIG['site_id'], items=self._summaries(cards, search_url), page=page, has_more=False,
                          source_url=search_url, source_urls={'search_url': search_url, 'keyword': keyword})

    def _chapter_refs(self, tree, detail_url):
        result = []
        seen = set()
        for node in tree.xpath('//ul[contains(@class, "comic-chapters")]//li/a'):
            href = self._url(detail_url, node.get('href'))
            title = self._best_title(node.get('title'), node.get('aria-label'), self._text(node))
            if not href or href in seen or not title or title in ('开始阅读', '继续阅读', '阅读'):
                continue
            seen.add(href)
            result.append((href, title))
        def order_key(pair):
            original_index, (url, _title) = pair
            match = re.search(r'/(\d+)(?:\.html)?/?$', url.split('?', 1)[0])
            return (0, int(match.group(1)), original_index) if match else (1, original_index, 0)

        ordered = sorted(enumerate(result), key=order_key)
        return [ChapterRef(chapter_ref=encode_ref(url), index=index, title=title, url=url, source_urls={'detail_url': detail_url, 'chapter_url': url})
                for index, (_original, (url, title)) in enumerate(ordered, 1)]

    def get_comic_detail(self, comic_ref):
        """Load a detail page and return metadata plus chapters."""
        detail_url = decode_ref(comic_ref)
        html = ''
        try:
            html = self.ctx.fetch_html(detail_url, mode='http', timeout=20)
        except Exception:
            html = ''
        tree = self._tree(html) if html else None
        chapters = self._chapter_refs(tree, detail_url) if tree is not None else []
        if not chapters:
            html = self.ctx.fetch_html(detail_url, mode='browser',
                                       wait_xpath='//ul[contains(@class, "comic-chapters")]', timeout=30)
            tree = self._tree(html)
            chapters = self._chapter_refs(tree, detail_url)
        title = ''
        for xpath in ('//h1[1]', '//h2[1]'):
            title_nodes = tree.xpath(xpath)
            if title_nodes and self._text(title_nodes[0]):
                title = self._text(title_nodes[0])
                break
        if not title:
            title_nodes = tree.xpath('//title[1]')
            title = self._text(title_nodes[0]).split(' - ')[0].strip() if title_nodes else ''
        cover = ''
        candidates = tree.xpath('//*[contains(concat(" ", normalize-space(@class), " "), " metas-image ")]//img')
        candidates += tree.xpath('//img[@src or @data-original or @data-src]')
        for node in candidates:
            value = node.get('data-original') or node.get('data-src') or node.get('src')
            candidate = self._url(detail_url, value)
            if self._cover_usable(candidate):
                cover = candidate
                break
        if not cover:
            for value in tree.xpath('//*[@data-original]/@data-original | //*[@data-src]/@data-src | //*[@data-bg]/@data-bg'):
                candidate = self._url(detail_url, value)
                if self._cover_usable(candidate):
                    cover = candidate
                    break
        desc = tree.xpath('//*[contains(@class, "description") or contains(@class, "intro") or @name="description"]')
        tags = [self._text(node) for node in tree.xpath('//*[contains(@class, "tag")]') if self._text(node)]
        chapters = self._chapter_refs(tree, detail_url)
        if not chapters:
            raise BrowseError('PARSE_EMPTY', '详情页没有章节')
        referer = self.CONFIG.get('image_referer') or self.SITE_URL
        return ComicDetail(site_id=self.CONFIG['site_id'], comic_ref=comic_ref, title=title, cover=ImageRef(url=cover, referer=referer) if cover else None,
                           cover_url=cover, detail_url=detail_url, description=self._text(desc[0]) if desc else '', tags=tags, chapters=chapters,
                           source_urls={'detail_url': detail_url, 'cover_url': cover})

    def list_chapters(self, comic_ref):
        return self.get_comic_detail(comic_ref).chapters

    _IMAGE_KEY_HEX = '355626526f52254a6640704a50796446'

    @classmethod
    def _decrypt_chapter_params(cls, html_text):
        """Decrypt the inline chapter params without requiring a browser."""
        match = re.search(r"params\s*=\s*'((?:\\.|[^'])*)'", str(html_text or ''))
        if not match:
            raise BrowseError('NO_IMAGES', '章节页面缺少 params')
        try:
            encoded = json.loads('"' + match.group(1).replace('"', '\\"') + '"')
            blob = base64.b64decode(encoded)
        except (TypeError, ValueError, UnicodeDecodeError) as exc:
            raise BrowseError('NO_IMAGES', '章节 params 编码无效') from exc
        if len(blob) <= 16:
            raise BrowseError('NO_IMAGES', '章节 params 密文长度不足')
        try:
            from Crypto.Cipher import AES
            from Crypto.Util.Padding import unpad
            key = bytes.fromhex(cls._IMAGE_KEY_HEX)
            plain = unpad(AES.new(key, AES.MODE_CBC, blob[:16]).decrypt(blob[16:]), AES.block_size)
            data = json.loads(plain.decode('utf-8'))
        except Exception as exc:
            raise BrowseError('NO_IMAGES', '章节 params 解密失败') from exc
        if not isinstance(data, dict):
            raise BrowseError('NO_IMAGES', '章节 params 内容无效')
        return data

    @classmethod
    def _image_urls_from_params(cls, params, chapter_url):
        raw_images = params.get('chapter_images') or []
        if not isinstance(raw_images, list):
            raise BrowseError('NO_IMAGES', '章节 params 解密后没有图片')
        hosts = params.get('images_hosts') or []
        host = str(params.get('images_domain') or (hosts[0] if isinstance(hosts, list) and hosts else '') or params.get('cdnurl') or '')
        encode_base64 = bool(params.get('images_base64'))
        urls = []
        for value in raw_images:
            item = str(value or '').strip()
            if not item:
                continue
            if encode_base64:
                try:
                    item = base64.b64decode(item).decode('utf-8')
                except Exception:
                    continue
            if item.lower().startswith(('data:', 'javascript:', 'mailto:')):
                continue
            if item.startswith('//'):
                item = 'https:' + item
            elif not item.startswith(('http://', 'https://')):
                item = (host.rstrip('/') + '/' + item.lstrip('/')) if host else urljoin(chapter_url, item)
            if is_normal_url(item) and item not in urls:
                urls.append(item)
        return urls

    def get_chapter_images(self, chapter_ref):
        """Fetch chapter HTML over HTTP and decrypt the inline image params locally."""
        chapter_url = decode_ref(chapter_ref)
        try:
            content = self.ctx.fetch_html(chapter_url, mode='http', timeout=20)
        except Exception as exc:
            raise BrowseError('UPSTREAM', '章节页面请求失败: %s' % str(exc)[:80]) from exc
        params = self._decrypt_chapter_params(content)
        urls = self._image_urls_from_params(params, chapter_url)
        if not urls:
            raise BrowseError('NO_IMAGES', '章节 params 解密后没有图片')
        referer = self.CONFIG.get('image_referer') or self.SITE_URL
        images = [ImageRef(url=url, referer=referer, kind='http',
                           source_urls={'chapter_url': chapter_url, 'image_url': url}) for url in urls]
        return ChapterImages(site_id=self.CONFIG['site_id'], chapter_ref=chapter_ref, images=images, total=len(images), preview_supported=True,
                             source_urls={'chapter_url': chapter_url, 'image_urls': urls})

    # Legacy CLI methods remain intentionally compatible with ComicCrawler tabs.
    def search_comic(self, comic_name, comic_id=None):
        self.crawler.tab.get(self.crawler.site_config['site_url'])
        self.crawler.tab.ele(self.locators['search_input']).input(comic_name)
        self.crawler.tab.ele(self.locators['search_button']).click()
        time.sleep(0.5)
        href = self.crawler.tab.ele(self.locators['search_result']).attr('href')
        return self.crawler.tab.new_tab(href)

    def get_chapter_count(self, target_comic_tab):
        return len(target_comic_tab.eles(self.locators['chapter_list']))

    def get_cover_image(self, target_comic_tab):
        try:
            cover_ele = target_comic_tab.ele(self.locators['cover_image'])
            cover_url = cover_ele.attr('src')
            if not is_normal_url(cover_url):
                cover_url = cover_ele.attr(self.image_attr)
            print('封面图片URL: {}'.format(cover_url))
            return cover_url
        except Exception as exc:
            print('获取封面图片失败: {}'.format(exc))
            return None

    def get_chapter_image_urls(self, chapter_tab, max_img_num=None):
        values = chapter_tab.run_js(self._CHAPTER_IMAGES_JS, timeout=10) or []
        urls = [value for value in values if is_normal_url(value)]
        return urls

    def collect_chapter_images(self, chapter_info, max_wait_time=3):
        chapter_num = chapter_info['chapter_num']
        chapter_url = chapter_info['url']
        main_tab = chapter_info['main_tab']
        try:
            chapter_tab = main_tab.new_tab(chapter_url)
            time.sleep(2)
            start = time.time()
            retry_count = 0
            max_retries = 3
            urls = []
            while retry_count <= max_retries:
                urls = self.get_chapter_image_urls(chapter_tab)
                if urls:
                    break
                if time.time() - start >= max_wait_time:
                    if retry_count < max_retries:
                        retry_count += 1
                        chapter_tab.get(chapter_url)
                        time.sleep(1)
                        start = time.time()
                    else:
                        chapter_tab.close()
                        return {'chapter_num': chapter_num, 'title': chapter_info.get('title', ''), 'herf_list': []}
                else:
                    time.sleep(0.5)
            chapter_tab.close()
            return {'chapter_num': chapter_num, 'title': chapter_info.get('title', ''), 'herf_list': urls}
        except Exception as exc:
            print('处理章节{}时出错: {}'.format(chapter_num, exc))
            return {'chapter_num': chapter_num, 'title': chapter_info.get('title', ''), 'herf_list': []}

    def collect_chapters_images(self, target_comic_tab, chapter_start=1, chapter_end=0, max_threads=3, progress_callback=None):
        chapter_eles = target_comic_tab.eles(self.locators['chapter_list'])
        total = len(chapter_eles)
        first_href = target_comic_tab.ele(self.locators['chapter_link'].replace('num', '1'), timeout=5).attr('href')
        titles = [' '.join((element.text or '').split()) for element in chapter_eles]
        end = min(chapter_end, total) if chapter_end > 0 else total
        if chapter_start > total:
            return []
        results = []
        for start in range(max(chapter_start, 1), end + 1, max_threads):
            batch = []
            threads = []
            for number in range(start, min(start + max_threads, end + 1)):
                info = {'chapter_num': number, 'url': re.sub(r'/\d+\.html$', '/{}.html'.format(number), first_href),
                        'title': titles[number - 1] or '第{}章'.format(number), 'main_tab': self.crawler.tab}
                thread = threading.Thread(target=lambda value: results.append(self.collect_chapter_images(value)), args=(info,))
                threads.append(thread)
                thread.start()
            for thread in threads:
                thread.join()
            if progress_callback:
                for _ in threads:
                    progress_callback()
        return results
