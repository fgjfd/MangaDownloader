# 登录要求：无需登录
# Cookie 支持：不需要 Cookie
# 登录说明：免登录即可浏览、搜索、读取公开章节；无需填写 Cookie
import time
import re
import threading
import base64
import zlib
from urllib.parse import quote_plus, urljoin, urlparse

from lxml import html

from server.models import (ChapterImages, ChapterRef, ComicDetail, ComicSummary,
                            HomeFeed, HomeItem, HomeSection, ImageRef, PageResult)
from server.plugin_base import BrowseError, SitePlugin
from server.refs import decode_ref, encode_ref
from utils import is_normal_url

# 站点登录标注：REQUIRES_LOGIN=False；SUPPORTS_COOKIE_INPUT=False；免登录可用；公开章节可直接浏览、搜索与下载，无需填写 Cookie

class BaoziCrawler(SitePlugin):
    """包子漫画爬虫"""

    # 站点元数据
    SITE_NAME = '包子漫画'
    SITE_URL = 'https://cn.bzmanga.com/classify'

    CATEGORIES = [
        {'id': 'rexue', 'name': '热血', 'url': 'https://cn.bzmanga.com/classify?type=rexie'},
        {'id': 'xuanhuan', 'name': '玄幻', 'url': 'https://cn.bzmanga.com/classify?type=xuanhuan'},
        {'id': 'lianai', 'name': '恋爱', 'url': 'https://cn.bzmanga.com/classify?type=lianai'},
        {'id': 'gufeng', 'name': '古风', 'url': 'https://cn.bzmanga.com/classify?type=gufeng'},
        {'id': 'qihuan', 'name': '奇幻', 'url': 'https://cn.bzmanga.com/classify?type=qihuan'},
        {'id': 'kehuan', 'name': '科幻', 'url': 'https://cn.bzmanga.com/classify?type=kehuan'},
        {'id': 'xuanyi', 'name': '悬疑', 'url': 'https://cn.bzmanga.com/classify?type=xuanyi'},
        {'id': 'chuanyue', 'name': '穿越', 'url': 'https://cn.bzmanga.com/classify?type=chuanyue'},
        {'id': 'dushi', 'name': '都市', 'url': 'https://cn.bzmanga.com/classify?type=dushi'},
        {'id': 'zongcai', 'name': '总裁', 'url': 'https://cn.bzmanga.com/classify?type=zongcai'},
        {'id': 'gaoxiao', 'name': '搞笑', 'url': 'https://cn.bzmanga.com/classify?type=gaoxiao'},
        {'id': 'wuxia', 'name': '武侠', 'url': 'https://cn.bzmanga.com/classify?type=wuxia'},
        {'id': 'guoman', 'name': '国漫', 'url': 'https://cn.bzmanga.com/classify?region=cn'},
        {'id': 'riben', 'name': '日本', 'url': 'https://cn.bzmanga.com/classify?region=jp'},
        {'id': 'hanguo', 'name': '韩国', 'url': 'https://cn.bzmanga.com/classify?region=kr'},
    ]
    CATEGORY_CONFIG = {'mode': 'http', 'link_contains': ['/comic/'], 'exclude_contains': ['/genre/'], 'wait_xpath': '//a[contains(@class,"comics-card__poster")]', 'scroll_times': 1}
    REQUIRES_LOGIN = False
    SUPPORTS_COOKIE_INPUT = False
    # 登录说明：免登录可用；公开章节可直接浏览、搜索与下载，无需填写 Cookie
    LOGIN_NOTE = "免登录可用；公开章节可直接浏览、搜索与下载，无需填写 Cookie"
    NEEDS_BROWSER = False
    HOME_MODE = 'recommendations'
    HEALTH_PROBE_KEYWORD = '斗破苍穹'

    # 站点配置
    CONFIG = {
        'site_url': 'https://cn.bzmanga.com/classify',
        'locators': {
            'search_result': 'xpath:/html/body/div/div/div/div[2]/div[2]/div[1]/a[1]',
            'cover_image': 'xpath:/html/body/div/div/div/div[2]/div[1]/div[3]/div/div[1]/amp-img/img',
            'chapter_link_template': 'xpath:/html/body/div/div/div/div[2]/div[3]/div/div[2]/div[1]/a',
            'chapter_image_filtered': 'xpath:(//ul/div[@data-v-67784caa])[num]/amp-img',
        },
        'image_attr': 'src',
        'chapter_group_size': None,
        'download_mode': 'thread_only',  # 纯多线程模式
        'image_referer': 'https://cn.bzmanga.com/',
        'browse': {
            'site_id': 'baozi',
        },
    }

    def __init__(self, crawler):
        super().__init__(crawler)

    @staticmethod
    def _document(source):
        return html.fromstring(source or '<html></html>')

    _REF_ORIGIN = 'https://cn.bzmanga.com'

    @classmethod
    def _ref_for_url(cls, url):
        """Encode short URLs normally; compress long chapter URLs to fit the ref limit."""
        try:
            encoded = encode_ref(url)
        except ValueError:
            encoded = ''
        if encoded and len(encoded) <= 160:
            return encoded
        text = str(url or '')
        payload = text
        if text.startswith(cls._REF_ORIGIN):
            payload = text[len(cls._REF_ORIGIN):] or '/'
        elif text.startswith('http://cn.bzmanga.com'):
            payload = text[len('http://cn.bzmanga.com'):] or '/'
        # Raw DEFLATE of the site-relative URL is shorter than zlib-wrapped
        # full URLs, keeping even long comic/chapter slugs within 160 chars.
        compressor = zlib.compressobj(9, zlib.DEFLATED, -15)
        raw = compressor.compress(payload.encode('utf-8')) + compressor.flush()
        return 'zb' + base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')

    @classmethod
    def _url_from_ref(cls, ref):
        value = str(ref or '')
        if value.startswith('zb') and len(value) > 2:
            try:
                raw = base64.urlsafe_b64decode(value[2:] + '=' * (-len(value[2:]) % 4))
            except (ValueError, TypeError):
                raw = None
            if raw is not None:
                try:
                    text = zlib.decompress(raw, -15).decode('utf-8')
                    if text.startswith('/'):
                        return cls._REF_ORIGIN + text
                    if text.startswith(('http://', 'https://')):
                        return text
                except (ValueError, TypeError, zlib.error, UnicodeDecodeError):
                    pass
                try:
                    # Legacy refs were zlib-wrapped full URLs.
                    return zlib.decompress(raw).decode('utf-8')
                except (ValueError, TypeError, zlib.error, UnicodeDecodeError):
                    pass
        return decode_ref(value)

    @staticmethod
    def _text(value):
        return ' '.join(str(value or '').split())

    @staticmethod
    def _absolute(base, value):
        value = (value or '').strip()
        if not value:
            return ''
        candidate = urljoin(base, value)
        return candidate if urlparse(candidate).scheme in ('http', 'https') else ''

    @classmethod
    def _card_title(cls, card):
        for attr in ('title', 'aria-label'):
            value = cls._text(card.get(attr))
            if value:
                return value
        candidates = card.xpath(
            './/*[contains(concat(" ", normalize-space(@class), " "), " title ")]/text()'
            ' | .//img[@alt]/@alt | .//amp-img[@alt]/@alt | .//h1/text() | .//h2/text() | .//h3/text()')
        for value in candidates:
            title = cls._text(value)
            if title and not re.fullmatch(r'(热血|冒险|搞笑|校园|恋爱|科幻)(\s+(热血|冒险|搞笑|校园|恋爱|科幻))*', title):
                return title
        text = cls._text(card.text_content())
        return text.split('  ')[0] if text else ''

    @classmethod
    def _card_cover(cls, card, base):
        # Actual HTML may use <amp-img src="..."> directly (no nested <img>), while test/legacy HTML nests <img>.
        images = card.xpath('.//amp-img | .//img')
        values = []
        for image in images:
            for attr in ('data-src', 'src'):
                value = cls._absolute(base, image.get(attr, ''))
                if value and value not in values:
                    values.append(value)
        real = [value for value in values if 'default_cover.png' not in value]
        return (real or values or [''])[0]

    @classmethod
    def _cards(cls, source, base):
        document = cls._document(source)
        cards = []
        seen = set()
        for anchor in document.xpath('//a[starts-with(@href, "/comic/")]'):
            detail_url = cls._absolute(base, anchor.get('href', ''))
            if not detail_url or detail_url in seen:
                continue
            title = cls._card_title(anchor)
            if not title or title.upper() in ('SITEMAP', '导航'):
                continue
            seen.add(detail_url)
            cards.append((title, detail_url, cls._card_cover(anchor, base)))
        return cards

    def _fetch(self, url, wait_xpath=None):
        return self.ctx.fetch_html(url, mode='http', wait_xpath=wait_xpath)

    def get_home_feed(self, page=1):
        home_url = self.SITE_URL
        source = self._fetch(home_url, 'xpath://a[starts-with(@href, "/comic/")]')
        cards = self._cards(source, home_url)
        items = [HomeItem(
            title=title,
            comic_ref=self._ref_for_url(detail_url),
            detail_url=detail_url,
            cover=ImageRef(url=cover) if cover else None,
            cover_url=cover,
            source_urls={'home_url': home_url, 'section_url': home_url,
                         'detail_url': detail_url, 'cover_url': cover},
        ) for title, detail_url, cover in cards]
        section = HomeSection(id='classify', title='分类推荐', layout='grid',
                              section_url=home_url, items=items,
                              source_urls={'home_url': home_url, 'section_url': home_url})
        return HomeFeed(site_id=self._site_id(), home_url=home_url,
                        status='ok' if items else 'search_only', sections=[section] if items else [],
                        notice='' if items else '首页暂无可解析推荐，请使用站内搜索',
                        source_urls={'home_url': home_url})

    def search_comics(self, keyword, page=1):
        url = 'https://cn.bzmanga.com/search?q=' + quote_plus(keyword)
        source = self._fetch(url, 'xpath://a[starts-with(@href, "/comic/")]')
        items = []
        for title, detail_url, cover in self._cards(source, url):
            items.append(ComicSummary(
                site_id=self._site_id(), comic_ref=self._ref_for_url(detail_url), title=title,
                cover=ImageRef(url=cover) if cover else None, cover_url=cover,
                detail_url=detail_url,
                source_urls={'search_url': url, 'detail_url': detail_url, 'cover_url': cover}))
        return PageResult(site_id=self._site_id(), items=items, page=page,
                          source_url=url, source_urls={'search_url': url})

    def get_comic_detail(self, comic_ref):
        detail_url = self._url_from_ref(comic_ref)
        source = self._fetch(detail_url, 'xpath://a[contains(@class, "comics-chapters__item")]')
        document = self._document(source)
        title_values = document.xpath('//h1//text() | //*[contains(@class, "comic-title")]//text() | //title/text()')
        title = next((self._text(value) for value in title_values if self._text(value)), '')
        cover = ''
        cover_nodes = document.xpath('//amp-img//img | //img')
        for image in cover_nodes:
            cover = self._absolute(detail_url, image.get('data-src') or image.get('src'))
            if cover and 'default_cover.png' not in cover:
                break
        author_values = document.xpath('//*[contains(@class, "author")]//text()')
        description_values = document.xpath('//*[contains(@class, "intro")]//text() | //meta[@name="description"]/@content')
        tags = [self._text(value) for value in document.xpath('//*[contains(@class, "tag")]//text()') if self._text(value)]
        chapters = []
        for index, entry in enumerate(self._collect_chapter_entries_from_html(source), 1):
            chapter_url = self._absolute(detail_url, entry['url'])
            if not chapter_url:
                continue
            chapters.append(ChapterRef(
                chapter_ref=self._ref_for_url(chapter_url), index=index, title=entry['title'] or '第%d章' % index,
                url=chapter_url, source_urls={'detail_url': detail_url, 'chapter_url': chapter_url}))
        return ComicDetail(site_id=self._site_id(), comic_ref=comic_ref, title=title,
                           cover=ImageRef(url=cover) if cover else None, cover_url=cover,
                           detail_url=detail_url,
                           author=self._text(' '.join(author_values)),
                           description=self._text(' '.join(description_values)), tags=tags,
                           chapters=chapters,
                           source_urls={'detail_url': detail_url, 'cover_url': cover})

    @classmethod
    def _collect_chapter_entries_from_html(cls, source):
        by_key = {}
        document = cls._document(source)
        for item in document.xpath('//a[contains(@class, "comics-chapters__item")]'):
            href = item.get('href', '')
            match = re.search(r'section_slot=(\d+).*?chapter_slot=(\d+)', href)
            if not match:
                continue
            key = (int(match.group(1)), int(match.group(2)))
            title = cls._best_title(item.get('title'), cls._text(item.text_content()))
            if key not in by_key:
                by_key[key] = {'url': href, 'title': title}
        return [by_key[key] for key in sorted(by_key)]

    def get_chapter_images(self, chapter_ref):
        chapter_url = self._url_from_ref(chapter_ref)
        # Chapter readers are paginated (title suffix "(1/6)") and lazy-render each page.
        # Follow the same-chapter next-page links through HTTP instead of returning only page 1.
        content = self.ctx.fetch_html(chapter_url, mode='http', wait_xpath=None)
        document = self._document(content)
        official = document.xpath('//meta[@property="og:url"]/@content | //link[@rel="canonical"]/@href')
        current_url = self._absolute(chapter_url, official[0]) if official else chapter_url
        page_root = current_url[:-5] if current_url.endswith('.html') else current_url
        seen_pages = set()
        seen_urls = set()
        urls = []
        page = 1
        while current_url and current_url not in seen_pages and page <= 100:
            seen_pages.add(current_url)
            if page > 1:
                content = self.ctx.fetch_html(current_url, mode='http', wait_xpath=None)
                document = self._document(content)
            page_urls = self._chapter_image_urls_from_document(document, current_url)
            for url in page_urls:
                if url not in seen_urls:
                    seen_urls.add(url)
                    urls.append(url)
            next_url = ''
            next_match = re.search(r'<a[^>]*id=["\']next-chapter["\'][^>]*href=["\']([^"\']+)', str(content))
            if not next_match:
                next_match = re.search(r'<div[^>]*class=["\'][^"\']*next_chapter[^"\']*["\'][^>]*>\s*<a[^>]*href=["\']([^"\']+)', str(content))
            if not next_match:
                next_match = re.search(r'<div[^>]*class=["\'][^"\']*next_chapter[^"\']*["\'][^>]*>.*?href=["\']([^"\']+)', str(content), re.S)
            if next_match:
                candidate = self._absolute(current_url, next_match.group(1))
                if candidate and re.match(r'^' + re.escape(page_root) + r'(?:_\d+)?\.html$', candidate):
                    next_url = candidate
            current_url = next_url
            page += 1
        if not urls:
            page_text = str(content or '')
            try:
                page_text += ' ' + self._document(content).text_content()
            except Exception:
                pass
            if any(marker in page_text for marker in ('屏蔽处理', '部份数据缺少', '部分数据缺少')):
                raise BrowseError('CHAPTER_BLOCKED', '包子漫画该章节已被源站屏蔽（页面无可用图片）')
            raise BrowseError('NO_IMAGES', '包子漫画章节没有可用图片')
        referer = self.CONFIG.get('image_referer') or 'https://cn.bzmanga.com/'
        images = [ImageRef(url=url, referer=referer, kind='http',
                           source_urls={'chapter_url': chapter_url, 'image_url': url}) for url in urls]
        return ChapterImages(site_id=self._site_id(), chapter_ref=chapter_ref,
                             images=images, total=len(images), preview_supported=True,
                             source_urls={'chapter_url': chapter_url})

    def _chapter_image_urls_from_document(self, document, base_url):
        """Extract only real chapter panels; ignore recommendation cover cards."""
        nodes = document.xpath('//*[starts-with(@id, "chapter-img-")]')
        if not nodes:
            nodes = document.xpath('//amp-img | //img')
        urls = []
        for node in nodes:
            value = ''
            candidates = [node] + node.xpath('.//img')
            for candidate in candidates:
                for attr in ('data-src', 'src'):
                    raw = (candidate.get(attr) or '').strip()
                    if raw and not raw.startswith('data:'):
                        value = raw
                        break
                if value:
                    break
            if not value:
                continue
            url = self._absolute(base_url, value)
            lowered = (url or '').lower()
            if (not url or 'default_cover.png' in lowered or 'placeholder' in lowered or
                    '/cover/' in lowered or '/ad/' in lowered or 'logo' in lowered):
                continue
            if url not in urls:
                urls.append(url)
        return urls

    def search_comic(self, comic_name, comic_id=None):
        search_url = f"https://cn.bzmanga.com/search?q={comic_name}"
        print(f"正在搜索漫画: {comic_name}")
        print(f"搜索URL: {search_url}")

        self.crawler.tab.get(search_url)
        time.sleep(2)

        result_ele = self.crawler.tab.ele(self.locators['search_result'], timeout=10)
        href = result_ele.attr('href')
        print(f"搜索结果链接: {href}")

        target_comic_tab = self.crawler.page.new_tab(href)
        return target_comic_tab

    def _collect_chapter_entries(self, target_comic_tab):
        """从详情页完整章节列表提取章节条目，按章节号升序返回 [{url, title}]

        包子漫画详情页章节列表（a.comics-chapters__item）为静态渲染（无头模式同样
        可用），但列表含重复项（首尾各有最新几章），需按 (section_slot, chapter_slot)
        去重，章节名（"第1186话 再一次"）与章节号正确对应。
        """
        try:
            items = target_comic_tab.eles(
                'xpath://a[contains(@class, "comics-chapters__item")]', timeout=10)
            by_key = {}
            for item in items:
                href = item.attr('href') or ''
                m = re.search(r'section_slot=(\d+).*?chapter_slot=(\d+)', href)
                if not m:
                    continue
                key = (int(m.group(1)), int(m.group(2)))
                title = ' '.join((item.text or '').split())
                if key not in by_key:
                    by_key[key] = {'url': href, 'title': title}
            entries = [by_key[k] for k in sorted(by_key)]
            print(f"章节列表: {len(entries)} 个唯一章节（含章节名）")
            return entries
        except Exception as e:
            print(f"获取章节列表失败: {e}")
            return []

    def get_chapter_count(self, target_comic_tab):
        """获取章节总数：优先用完整章节列表（去重），失败回退模板URL提取最大章节号"""
        # 尝试完整章节列表（含真实章节名）
        entries = self._collect_chapter_entries(target_comic_tab)
        if entries:
            self._chapter_entries = entries
            return len(entries)
        self._chapter_entries = []
        # 回退：从"最新章节"链接提取最大章节号（章节名不可用，collect阶段回退"第N章"）
        try:
            chapter_ele = target_comic_tab.ele(self.locators['chapter_link_template'], timeout=5)
            href = chapter_ele.attr('href')
            print(f"章节链接模板: {href}")

            # 从href中提取最大章节号，如 chapter_slot=271 -> 271
            match = re.search(r'chapter_slot=(\d+)', href)
            if match:
                count = int(match.group(1))
                print(f"最大章节数: {count}")
                # 保存模板URL供后续使用
                self.chapter_url_template = href
                return count
            else:
                print(f"无法从URL中提取章节号: {href}")
        except Exception as e:
            print(f"获取章节数失败: {e}")

        return 0

    def _get_chapter_title(self, num):
        """按章节号取章节名（回退逻辑：模板模式无真实标题时用"第N章"）"""
        entries = getattr(self, '_chapter_entries', None) or []
        if num - 1 < len(entries):
            title = entries[num - 1].get('title', '')
            if title:
                return title
        return f"第{num}章"

    def _click_continue_view(self, chapter_tab):
        """检查是否有'继续查看'按钮，有则点击并等待"""
        try:
            html = chapter_tab.html
            if '继续查看' in html:
                continue_btn = chapter_tab.ele('text:继续查看', timeout=3)
                if continue_btn:
                    continue_btn.click()
                    print("点击了'继续查看'按钮，等待图片加载...")
                    time.sleep(2)
                    return True
        except Exception as e:
            print(f"处理'继续查看'时出错: {e}")
        return False

    def _get_max_image_count(self, chapter_tab):
        """从HTML中统计ul下含有data-v-67784caa的div数量"""
        try:
            html = chapter_tab.html
            # 统计匹配的div数量
            matches = re.findall(r'<div[^>]*data-v-67784caa[^>]*>', html)
            count = len(matches)
            print(f"最大图片数: {count}")
            return count, html
        except Exception as e:
            print(f"获取最大图片数失败: {e}")
            return 0, ""

    def get_chapter_image_urls(self, chapter_tab, html):
        """从HTML中统一提取图片URL"""
        urls = []
        base = getattr(chapter_tab, 'url', '') if chapter_tab is not None else self.SITE_URL
        try:
            document = self._document(html)
            values = []
            for node in document.xpath('//amp-img | //img'):
                for attr in ('data-src', 'src'):
                    value = (node.get(attr) or '').strip()
                    if value and value not in values:
                        values.append(value)
            for value in values:
                if value.startswith('data:'):
                    continue
                url = self._absolute(base, value)
                if not url or 'default_cover.png' in url or 'placeholder' in url.lower():
                    continue
                if url not in urls:
                    urls.append(url)
        except (TypeError, ValueError):
            print('从HTML提取图片URL失败')
        print(f'提取到 {len(urls)} 张有效图片')
        return urls

    def collect_chapter_images(self, chapter_info, max_wait_time=3):
        chapter_num = chapter_info['chapter_num']
        chapter_url = chapter_info['url']
        main_tab = chapter_info['main_tab']

        print(f"正在处理章节{chapter_num}: {chapter_url}")

        try:
            chapter_tab = main_tab.new_tab(chapter_url)
            time.sleep(1)

            # 检查并点击"继续查看"
            self._click_continue_view(chapter_tab)

            start_time = time.time()
            retry_count = 0
            max_retries = 3
            max_img_num = 0
            html = ""

            while retry_count <= max_retries:
                max_img_num, html = self._get_max_image_count(chapter_tab)

                if max_img_num > 0:
                    print(f"章节{chapter_num}检测到{max_img_num}张图片")
                    break

                elapsed = time.time() - start_time
                if elapsed >= max_wait_time:
                    if retry_count < max_retries:
                        retry_count += 1
                        print(f"章节{chapter_num} ⚠️ {max_wait_time}秒内未检测到图片，第{retry_count}次重新加载页面...")
                        chapter_tab.get(chapter_url)
                        time.sleep(1)
                        self._click_continue_view(chapter_tab)
                        start_time = time.time()
                    else:
                        print(f"章节{chapter_num} ✗ 已达到最大重试次数({max_retries})，仍未检测到图片")
                        chapter_tab.close()
                        return {
                            'chapter_num': chapter_num,
                            'title': chapter_info.get('title', ''),
                            'herf_list': []
                        }
                else:
                    time.sleep(0.5)

            herf_list = self.get_chapter_image_urls(chapter_tab, html)

            chapter_tab.close()

        except Exception as e:
            print(f"处理章节{chapter_num}时出错: {e}")
            herf_list = []

        return {
            'chapter_num': chapter_num,
            'title': chapter_info.get('title', ''),
            'herf_list': herf_list
        }

    def collect_chapters_images(self, target_comic_tab, chapter_start=1, chapter_end=0, max_threads=3, progress_callback=None):
        print(f"设置最大同时收集线程数: {max_threads}")

        all_chapters_num = self.get_chapter_count(target_comic_tab)
        print(f"总章节数: {all_chapters_num}")

        if all_chapters_num == 0:
            print("未获取到章节数，退出")
            return []

        actual_start = max(chapter_start, 1)
        actual_end = min(chapter_end, all_chapters_num) if chapter_end > 0 else all_chapters_num

        if actual_start > all_chapters_num:
            print(f"起始章节 {actual_start} 超过总章节数 {all_chapters_num}")
            return []

        print(f"将下载第 {actual_start}-{actual_end} 章，共 {actual_end - actual_start + 1} 章")

        # 生成章节列表：优先用完整章节列表（真实URL+章节名），回退模板URL替换
        entries = getattr(self, '_chapter_entries', None) or []
        if not entries:
            entries = self._collect_chapter_entries(target_comic_tab)
            self._chapter_entries = entries
        if not entries and getattr(self, 'chapter_url_template', None):
            entries = [{'url': re.sub(r'chapter_slot=\d+', f'chapter_slot={num}',
                                      self.chapter_url_template),
                        'title': f"第{num}章"} for num in range(1, all_chapters_num + 1)]

        all_chapters_data = []
        current_chapter = actual_start

        while current_chapter <= actual_end:
            group_end = min(current_chapter + max_threads - 1, actual_end)
            print(f"\n处理章节范围: {current_chapter}-{group_end}")

            batch_chapters_info = []
            for num in range(current_chapter, group_end + 1):
                entry = entries[num - 1] if num - 1 < len(entries) else {}
                chapter_url = entry.get('url') or (
                    re.sub(r'chapter_slot=\d+', f'chapter_slot={num}',
                           getattr(self, 'chapter_url_template', '')) if getattr(self, 'chapter_url_template', '') else '')
                title = entry.get('title') or self._get_chapter_title(num)

                batch_chapters_info.append({
                    'chapter_num': num,
                    'url': chapter_url,
                    'title': title,
                    'main_tab': self.crawler.tab
                })
                print(f"准备处理第{num}章节: {chapter_url}")

            threads = []
            results = []

            def thread_wrapper(chapter_info):
                result = self.collect_chapter_images(chapter_info)
                results.append(result)

            for chapter_info in batch_chapters_info:
                thread = threading.Thread(target=thread_wrapper, args=(chapter_info,))
                threads.append(thread)
                thread.start()

            for thread in threads:
                thread.join()

            all_chapters_data.extend(results)
            for _ in results:
                if progress_callback:
                    progress_callback()
            current_chapter = group_end + 1

        return all_chapters_data
