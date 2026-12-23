# 登录要求：需要登录（完整/付费功能）
# Cookie 支持：支持，用户可在诊断页填写 Cookie
# 登录说明：免费章节可浏览/搜索/阅读；付费或会员章节需登录并填写 Cookie
import time
import threading
import re
import json
from html import unescape
from urllib.parse import quote, urljoin

import requests
from lxml import html as lxml_html

from utils import is_normal_url
from server.plugin_base import BrowseError, NotSupportedError, SitePlugin
from server.models import (ChapterImages, ChapterRef, ComicDetail, ComicSummary,
                            HomeFeed, HomeItem, HomeSection, ImageRef, PageResult)
from server.refs import decode_ref, encode_ref

# 站点登录标注：REQUIRES_LOGIN=True；SUPPORTS_COOKIE_INPUT=True；免费章节可直接浏览/搜索；付费/会员章节需登录并填写 Cookie

class KuaikanCrawler(SitePlugin):
    """快看漫画爬虫（纯桌面web方案）"""
    
    # 站点元数据
    SITE_NAME = '快看漫画'
    SITE_URL = 'https://www.kuaikanmanhua.com/'

    CATEGORIES = [
        {'id': 'lianai', 'name': '恋爱', 'url': 'https://www.kuaikanmanhua.com/tag/20'},
        {'id': 'gufeng', 'name': '古风', 'url': 'https://www.kuaikanmanhua.com/tag/46'},
        {'id': 'danvzhu', 'name': '大女主', 'url': 'https://www.kuaikanmanhua.com/tag/77'},
        {'id': 'chuanyue', 'name': '穿越', 'url': 'https://www.kuaikanmanhua.com/tag/80'},
        {'id': 'xiaoyuan', 'name': '校园', 'url': 'https://www.kuaikanmanhua.com/tag/74'},
        {'id': 'xuanhuan', 'name': '玄幻', 'url': 'https://www.kuaikanmanhua.com/tag/63'},
        {'id': 'zongcai', 'name': '总裁', 'url': 'https://www.kuaikanmanhua.com/tag/52'},
        {'id': 'xuanyi', 'name': '悬疑', 'url': 'https://www.kuaikanmanhua.com/tag/65'},
        {'id': 'feirenlei', 'name': '非人类', 'url': 'https://www.kuaikanmanhua.com/tag/92'},
        {'id': 'kongbu', 'name': '恐怖', 'url': 'https://www.kuaikanmanhua.com/tag/81'},
        {'id': 'yineng', 'name': '异能', 'url': 'https://www.kuaikanmanhua.com/tag/68'},
        {'id': 'qihuan', 'name': '奇幻', 'url': 'https://www.kuaikanmanhua.com/tag/22'},
        {'id': 'xitong', 'name': '系统', 'url': 'https://www.kuaikanmanhua.com/tag/86'},
        {'id': 'chongsheng', 'name': '重生', 'url': 'https://www.kuaikanmanhua.com/tag/89'},
    ]
    CATEGORY_CONFIG = {'mode': 'http', 'link_contains': ['/web/topic/'], 'exclude_contains': ['common-activity'], 'wait_xpath': 'a[href*="/web/topic/"]', 'scroll_times': 1}
    REQUIRES_LOGIN = True
    SUPPORTS_COOKIE_INPUT = True
    # 登录说明：免费章节可直接浏览/搜索；付费/会员章节需登录并填写 Cookie
    LOGIN_NOTE = "免费章节可直接浏览/搜索；付费/会员章节需登录并填写 Cookie"
    NEEDS_BROWSER = False
    HEALTH_PROBE_KEYWORD = '斗破'
    HOME_MODE = 'recommendations'
    
    # 站点配置
    CONFIG = {
        'site_url': 'https://www.kuaikanmanhua.com/',
        'locators': {
            # 桌面搜索页(/sou/)改版后的新版结构：搜索结果漫画链接为 /web/topic/{id} 格式
            'search_result': 'xpath:/html/body/div[1]/div[1]/div[1]/div[1]/div[3]/div[1]/div[1]/div[1]/a[1]',
            # 详情页(/web/topic/{id})封面
            'cover_image': 'xpath:/html/body/div[1]/div[1]/div[1]/div[1]/div[2]/div[1]/div[1]/div[1]/div[1]/img[3]',
            # 章节列表项（.episode-title 下的 .title-item，默认渲染50个）
            'chapter_list': 'xpath://div[contains(@class, "episode-title")]//div[contains(@class, "title-item")]',
            # 章节分组按钮（.episode-interval 下的 .interval-item，如"1 - 50"）
            'chapter_group_button': 'xpath://div[contains(@class, "episode-interval")]//div[contains(@class, "interval-item")]',
            # 章节阅读页(/webs/comic-next/{id})图片容器（.comicDetails > .imgList > .img-box）
            'chapter_image_parent': 'xpath:/html/body/div[1]/div[1]/div[1]/div[1]/div[4]/div[1]/div[1]/div',
            'chapter_image': 'xpath:/html/body/div[1]/div[1]/div[1]/div[1]/div[4]/div[1]/div[1]/div[num]/img[1]',
        },
        'image_attr': 'data-src',
        'chapter_group_size': 50
    }

    # 官方搜索API（桌面搜索页改版后，用于回退定位作品ID；ID与web详情页 /web/topic/{id} 一致）
    _SEARCH_API = 'https://www.kuaikanmanhua.com/search/mini/topic/title_and_author'
    _PC_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/120.0 Safari/537.36')
    _JUNK_TITLE_RE = re.compile(
        r'^(?:\d+(?:\.\d+)?\s*(?:万|亿)?\+?|TOP\.\d+|Created with Sketch\.?)$', re.I)

    def __init__(self, crawler):
        super().__init__(crawler)
        self.crawler = crawler
        self.locators = crawler.locators
        self.image_attr = crawler.image_attr
        # 每组分章数（章节列表按50章一组分页，需点击切换）
        self.group_size = self.crawler.site_config.get('chapter_group_size', 50)
        # 总章节数缓存（遍历全部分组统计一次后复用，避免重复点击）
        self._desktop_total = None

    def _site_id(self):
        return 'kuaikan_crawler'

    @staticmethod
    def _parse_nuxt(source):
        """Evaluate the server-rendered window.__NUXT__ payload with execjs (Node or Windows JScript)."""
        text = source.decode('utf-8', errors='replace') if isinstance(source, bytes) else str(source or '')
        marker = 'window.__NUXT__='
        start = text.find(marker)
        if start < 0:
            return None
        expression = text[start + len(marker):]
        end = expression.find('</script>')
        if end >= 0:
            expression = expression[:end]
        expression = expression.strip().rstrip(';').strip()
        if not expression.startswith('('):
            return None
        try:
            import execjs
        except ImportError:
            return None
        last_error = None
        for runtime_name in (None, 'Node', 'JScript'):
            try:
                runtime = execjs.get(runtime_name) if runtime_name else execjs.get()
                payload = runtime.eval(expression)
                if isinstance(payload, dict):
                    return payload
            except Exception as exc:  # noqa: BROAD_EXCEPT_OK - try next runtime
                last_error = exc
        if last_error is not None:
            print('Kuaikan Nuxt parse failed: %s' % last_error)
        return None

    def _http_nuxt(self, url):
        fetch = getattr(self.ctx, 'fetch_html', None)
        if not fetch:
            return None
        try:
            source = fetch(url, mode='http')
        except Exception:
            return None
        return self._parse_nuxt(source)

    @staticmethod
    def _text(node):
        if node is None:
            return ''
        value = node.text_content() if hasattr(node, 'text_content') else str(node)
        return re.sub(r'\s+', ' ', unescape(value or '')).strip()

    @staticmethod
    def _absolute(base, value):
        value = (value or '').strip()
        return urljoin(base, value) if value else ''

    def _fetch_source(self, url, mode='browser', wait_xpath=None, scroll_times=2):
        fetch = getattr(self.ctx, 'fetch_html', None)
        if fetch:
            content = fetch(url, mode=mode, wait_xpath=wait_xpath,
                            scroll_times=scroll_times)
        else:
            tab = getattr(self.crawler, 'tab', None)
            tab.get(url)
            content = getattr(tab, 'html', '')
        if isinstance(content, bytes):
            content = content.decode('utf-8', errors='replace')
        return str(content or ''), url

    def _fetch_document(self, url, mode='browser', wait_xpath=None, scroll_times=2):
        source, final_url = self._fetch_source(url, mode=mode, wait_xpath=wait_xpath,
                                               scroll_times=scroll_times)
        return lxml_html.fromstring(source), final_url

    def _topic_href(self, href):
        match = re.search(r'/web/topic/([^/?#]+)', href or '')
        return match.group(0) if match else ''

    def _valid_title(self, value):
        text = self._text(value)
        if not text or len(text) > 80 or self._JUNK_TITLE_RE.fullmatch(text):
            return ''
        if 'Created with Sketch' in text:
            return ''
        return text

    def _card_title(self, card, anchor):
        # Most Kuaikan cards carry the clean title in the anchor's title attribute.
        anchor_title = self._valid_title(anchor.get('title', ''))
        if anchor_title:
            return anchor_title
        roots = [anchor]
        if card is not None and card is not anchor:
            roots.append(card)
        title_xpaths = (
            './/*[contains(concat(" ", normalize-space(@class), " "), " itemTitle ")]',
            './/*[self::h1 or self::h2 or self::h3 or self::h4 '
            'or contains(concat(" ", normalize-space(@class), " "), " title ")]',
        )
        for root in roots:
            if root is None:
                continue
            for xpath in title_xpaths:
                for node in root.xpath(xpath):
                    text = self._valid_title(node)
                    if text:
                        return text
        # Some anchors are the title link itself ("错撩"); simple cards also have no class names.
        anchor_text = self._valid_title(anchor)
        if anchor_text and len(anchor_text) <= 60:
            return anchor_text
        # Cover-only anchors in the popularity list: find the sibling title with the same topic link.
        detail = self._topic_href(anchor.get('href', ''))
        for ancestor in list(anchor.iterancestors())[:5]:
            classes = ' ' + (ancestor.get('class') or '') + ' '
            if not any(key in classes for key in ('hovers', 'lists', 'item', 'items', 'listContent')):
                continue
            for node in ancestor.xpath(
                    './/*[contains(concat(" ", normalize-space(@class), " "), " itemTitle ") '
                    'or contains(concat(" ", normalize-space(@class), " "), " title ")]'):
                links = node.xpath('.//a[@href]')
                if detail and links and not any(self._topic_href(link.get('href', '')) == detail for link in links):
                    continue
                text = self._valid_title(node)
                if text and len(text) <= 60:
                    return text
        return ''

    def _card_cover(self, card, base):
        for image in card.xpath('.//img'):
            for attr in ('data-src', 'data-original', 'data-lazy-src', 'srcset', 'src'):
                value = image.get(attr, '').strip()
                if attr == 'srcset' and value:
                    value = value.split(',')[0].strip().split(' ')[0]
                if value and not value.lower().endswith(('.gif', 'blank.gif')) and is_normal_url(value):
                    return self._absolute(base, value)
            style = image.get('style', '')
            match = re.search(r"url\(['\"]?([^)'\"]+)", style)
            if match and is_normal_url(match.group(1)):
                return self._absolute(base, match.group(1))
        for attr in ('data-src', 'data-cover', 'data-image'):
            value = card.get(attr, '')
            if value and is_normal_url(value):
                return self._absolute(base, value)
        return ''

    def _topic_cards(self, document, base, anchors=None):
        records = {}
        order = []
        source = anchors if anchors is not None else document.xpath('//a[contains(@href, "/web/topic/")]')
        for anchor in source:
            href = self._topic_href(anchor.get('href', ''))
            if not href or 'common-activity' in href:
                continue
            detail_url = self._absolute(base, href)
            if detail_url not in records:
                records[detail_url] = {'title': '', 'cover': ''}
                order.append(detail_url)
            record = records[detail_url]
            if not record['title']:
                record['title'] = self._card_title(anchor, anchor)
            if not record['cover']:
                record['cover'] = self._card_cover(anchor, base)
        return [(records[url]['title'], url, records[url]['cover'])
                for url in order if records[url]['title']]

    def _feed_items(self, cards, final_url):
        items = []
        for title, detail_url, cover_url in cards:
            cover = ImageRef(url=cover_url, referer=self.SITE_URL,
                             source_urls={'home_url': final_url, 'cover_url': cover_url}) if cover_url else None
            items.append(HomeItem(title=title, comic_ref=encode_ref(detail_url),
                                  detail_url=detail_url, cover=cover,
                                  cover_url=cover_url,
                                  source_urls={'home_url': final_url, 'detail_url': detail_url,
                                               'cover_url': cover_url}))
        return items

    def _home_sections(self, document, final_url):
        scopes = [
            ('guess', '猜你喜欢', 'grid', './/div[contains(concat(" ", normalize-space(@class), " "), " leftLike ")]//a[contains(@href, "/web/topic/")]'),
            ('popularity', '人气榜', 'grid', './/div[contains(concat(" ", normalize-space(@class), " "), " popularityList ")]//a[contains(@href, "/web/topic/")]'),
            ('hot_new', '新作', 'grid', './/div[contains(concat(" ", normalize-space(@class), " "), " HottestNewWork ")]//a[contains(@href, "/web/topic/")]'),
            ('recommend', '推荐', 'grid', './/div[contains(concat(" ", normalize-space(@class), " "), " Recommend ")]//a[contains(@href, "/web/topic/")]'),
            ('score', '口碑榜', 'list', './/div[contains(concat(" ", normalize-space(@class), " "), " ScoreList ")]//a[contains(@href, "/web/topic/")]'),
            ('creators', '创作者', 'grid', './/div[contains(concat(" ", normalize-space(@class), " "), " ContributeArea ")]//a[contains(@href, "/web/topic/")]'),
        ]
        sections = []
        seen_urls = set()
        for section_id, title, layout, xpath in scopes:
            try:
                anchors = document.xpath(xpath)
            except Exception:
                anchors = []
            if not anchors:
                continue
            cards = [(name, url, cover) for name, url, cover in self._topic_cards(document, final_url, anchors)
                     if url not in seen_urls]
            for _, url, _ in cards:
                seen_urls.add(url)
            items = self._feed_items(cards, final_url)
            if items:
                sections.append(HomeSection(id=section_id, title=title, layout=layout, items=items,
                                            source_urls={'home_url': final_url}))
        if not sections:
            items = self._feed_items(self._topic_cards(document, final_url), final_url)
            if items:
                sections.append(HomeSection(id='recommendations', title='推荐', layout='grid', items=items,
                                            source_urls={'home_url': final_url}))
        return sections

    def _nuxt_category_cards(self, source, base):
        """Extract topic cards (including lazy cover URLs) from Kuaikan tag-page Nuxt state."""
        payload = self._parse_nuxt(source)
        if not isinstance(payload, dict):
            return []
        rows = []
        entries = payload.get('data')
        if isinstance(entries, list):
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                data_list = entry.get('dataList')
                if isinstance(data_list, list) and data_list:
                    rows.extend(data_list)
                result = entry.get('res')
                if isinstance(result, dict):
                    hits = result.get('hits')
                    if isinstance(hits, dict):
                        extra = hits.get('topicMessageList')
                        if isinstance(extra, list):
                            rows.extend(extra)
        records = {}
        order = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            topic_id = row.get('id') or row.get('topic_id')
            if not topic_id:
                continue
            detail_url = self._absolute(base, '/web/topic/%s' % topic_id)
            if detail_url not in records:
                records[detail_url] = {'title': '', 'cover': ''}
                order.append(detail_url)
            record = records[detail_url]
            if not record['title']:
                record['title'] = self._valid_title(row.get('title'))
            if not record['cover']:
                cover = (row.get('vertical_image_url') or row.get('cover_image_url')
                         or row.get('image_url') or '')
                cover = str(cover or '').strip()
                if cover:
                    record['cover'] = self._absolute(base, cover)
        return [(records[url]['title'], url, records[url]['cover'])
                for url in order if records[url]['title']]

    def get_category_feed(self, category_id, page=1):
        """Parse Kuaikan tag pages, using Nuxt dataList for lazy cover URLs."""
        category = None
        target = str(category_id or '').strip()
        for item in getattr(self.__class__, 'CATEGORIES', []) or []:
            if isinstance(item, dict) and target in (str(item.get('id') or ''), str(item.get('name') or '')):
                category = item
                break
        if category is None:
            raise NotSupportedError('category:%s' % category_id)
        category_url = str(category.get('url') or '')
        if not category_url:
            raise NotSupportedError('category:%s' % category_id)
        page = max(1, int(page or 1))
        if page > 1:
            category_url = category_url + ('&' if '?' in category_url else '?') + 'page=%d' % page
        source, final_url = self._fetch_source(category_url, mode='http')
        document = lxml_html.fromstring(source)
        fallback_cards = self._topic_cards(document, final_url)
        cards = self._nuxt_category_cards(source, final_url)
        if cards:
            fallback_map = {url: (title, cover) for title, url, cover in fallback_cards}
            merged = []
            seen = set()
            for title, url, cover in cards:
                if not cover and url in fallback_map:
                    cover = fallback_map[url][1]
                merged.append((title, url, cover))
                seen.add(url)
            for title, url, cover in fallback_cards:
                if url not in seen:
                    merged.append((title, url, cover))
                    seen.add(url)
            cards = merged
        else:
            cards = fallback_cards
        items = self._feed_items(cards, final_url)
        sections = []
        if items:
            sections.append(HomeSection(id=category.get('id') or target,
                                        title=category.get('name') or target,
                                        layout='grid', items=items, section_url=final_url,
                                        source_urls={'category_url': final_url}))
        return HomeFeed(site_id=self._site_id(), home_url=final_url,
                        status='ok' if sections else 'search_only', sections=sections,
                        notice='' if sections else '该分类暂无漫画',
                        source_urls={'category_url': final_url})

    def get_home_feed(self, page=1):
        final_url = self.SITE_URL
        sections = []
        # Kuaikan desktop home is server-rendered; try requests first, only fall back to the browser.
        for mode, scroll in (('http', 0), ('browser', 2)):
            try:
                document, final_url = self._fetch_document(
                    self.SITE_URL, mode=mode,
                    wait_xpath='//a[contains(@href, "/web/topic/")]', scroll_times=scroll)
                sections = self._home_sections(document, final_url)
                if sections:
                    break
            except Exception as exc:
                print('解析快看首页失败(%s): %s' % (mode, exc))
        if not sections:
            return HomeFeed(site_id=self._site_id(), home_url=final_url,
                            status='search_only', sections=[],
                            notice='未解析到首页推荐，可直接搜索漫画',
                            source_urls={'home_url': final_url})
        return HomeFeed(site_id=self._site_id(), home_url=final_url, status='ok',
                        sections=sections, source_urls={'home_url': final_url})

    def search_comics(self, keyword, page=1):
        api_url = 'https://www.kuaikanmanhua.com/search/mini/topic/title_and_author?q=%s&page=%d&size=10' % (quote(keyword), page)
        try:
            fetch = getattr(self.ctx, 'fetch_html', None)
            if fetch:
                source = fetch(api_url, mode='http')
            else:
                source = requests.get(api_url, headers={'User-Agent': self._PC_UA}, timeout=15).text
            if isinstance(source, bytes):
                source = source.decode('utf-8', errors='replace')
            data = json.loads(source)
        except Exception as exc:
            raise NotSupportedError('search') from exc
        hits = data.get('hits') if isinstance(data, dict) else None
        items = []
        for hit in hits or []:
            if not isinstance(hit, dict):
                continue
            topic_id = hit.get('id') or hit.get('topic_id')
            title = self._text(hit.get('title'))
            if not topic_id or not title:
                continue
            detail_url = 'https://www.kuaikanmanhua.com/web/topic/%s' % topic_id
            cover_url = hit.get('vertical_image_url') or hit.get('cover_image_url') or ''
            items.append(ComicSummary(site_id=self._site_id(), comic_ref=encode_ref(detail_url),
                                      title=title,
                                      cover=ImageRef(url=cover_url, referer=self.SITE_URL) if cover_url else None,
                                      cover_url=cover_url, detail_url=detail_url,
                                      source_urls={'search_url': api_url, 'detail_url': detail_url,
                                                   'cover_url': cover_url}))
        if not items:
            raise NotSupportedError('search')
        return PageResult(site_id=self._site_id(), items=items, page=page,
                          has_more=bool((data.get('total') or 0) > page * 10),
                          source_url=api_url, source_urls={'search_url': api_url})

    def _ref_url(self, comic_ref):
        raw = decode_ref(comic_ref)
        if raw.startswith('http'):
            return raw
        return self._absolute(self.SITE_URL, raw)

    def _tab_for_url(self, url):
        tab = getattr(self.ctx, 'tab', None) or getattr(self.crawler, 'tab', None)
        if tab is not None and hasattr(tab, 'get'):
            try:
                tab.set.load_mode.eager()
            except Exception:
                pass
            tab.get(url)
            return tab
        return None

    def _group_entries(self, tab, group_index):
        if not self.click_chapter_group(tab, group_index):
            raise BrowseError('CHAPTER_GROUPS', '无法切换到快看章节分组 %d' % group_index)
        try:
            elements = tab.eles(self.locators['chapter_list'], timeout=3)
        except Exception as exc:
            raise BrowseError('CHAPTER_GROUPS', '无法读取快看章节分组 %d' % group_index) from exc
        if not elements:
            raise BrowseError('CHAPTER_GROUPS', '快看章节分组 %d 为空' % group_index)
        entries = []
        for element in elements:
            title_attr = element.attr('title') if hasattr(element, 'attr') else ''
            title = self._best_title(title_attr, self._text(getattr(element, 'text', '') or ''))
            href = element.attr('href') if hasattr(element, 'attr') else ''
            if not href and hasattr(element, 'ele'):
                try:
                    href = element.ele('xpath:.//a[1]').attr('href')
                except Exception:
                    href = ''
            url = self._absolute(self.SITE_URL, href)
            if not url:
                raise BrowseError('CHAPTER_GROUPS', '快看章节缺少链接')
            entries.append((title or '第%d章' % (len(entries) + 1), url))
        return entries

    def _all_chapter_refs(self, tab, detail_url):
        try:
            group_count = len(tab.eles(self.locators['chapter_group_button'], timeout=3))
        except Exception as exc:
            raise BrowseError('CHAPTER_GROUPS', '无法读取快看章节分组按钮') from exc
        if group_count <= 0:
            raise BrowseError('CHAPTER_GROUPS', '快看详情页没有章节分组')
        entries = []
        for group_index in range(1, group_count + 1):
            entries.extend(self._group_entries(tab, group_index))
        result = []
        seen = set()
        for title, url in entries:
            if url in seen:
                continue
            seen.add(url)
            index = len(result) + 1
            result.append(ChapterRef(chapter_ref=encode_ref(url), index=index,
                                     title=title, url=url,
                                     source_urls={'detail_url': detail_url,
                                                  'chapter_url': url}))
        if not result:
            raise BrowseError('CHAPTER_GROUPS', '快看章节解析结果为空')
        return result

    def _row_chapters(self, rows, detail_url):
        result = []
        seen = set()
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            cid = row.get('id')
            if cid is None or str(cid) in seen:
                continue
            seen.add(str(cid))
            chapter_url = 'https://www.kuaikanmanhua.com/webs/comic-next/%s' % cid
            title = self._text(row.get('title')) or '第%d章' % (len(result) + 1)
            result.append(ChapterRef(chapter_ref=encode_ref(chapter_url),
                                     index=len(result) + 1, title=title, url=chapter_url,
                                     locked=bool(row.get('locked') or row.get('need_vip') or row.get('is_pay_comic')),
                                     source_urls={'detail_url': detail_url,
                                                  'chapter_url': chapter_url}))
        return result

    def _nuxt_chapters(self, tab, detail_url):
        if not hasattr(tab, 'run_js'):
            return []
        try:
            raw = tab.run_js("""
            try {
                var page = window.__NUXT__ && window.__NUXT__.data && window.__NUXT__.data[0];
                var list = page && page.comics;
                if (!Array.isArray(list) || !list.length) return '';
                return JSON.stringify(list.map(function(item) {
                    return {id: item.id !== undefined ? item.id : item.comic_id,
                            title: item.title || '',
                            locked: !!(item.locked || item.need_vip || item.is_pay_comic)};
                }));
            } catch (err) { return ''; }
            """, timeout=10)
        except Exception:
            return []
        if not raw or not isinstance(raw, str):
            return []
        try:
            rows = json.loads(raw)
        except (TypeError, ValueError):
            return []
        result = []
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            cid = row.get('id')
            if cid is None or str(cid) in seen:
                continue
            seen.add(str(cid))
            chapter_url = 'https://www.kuaikanmanhua.com/webs/comic-next/%s' % cid
            title = self._text(row.get('title')) or '第%d章' % (len(result) + 1)
            result.append(ChapterRef(chapter_ref=encode_ref(chapter_url),
                                     index=len(result) + 1, title=title, url=chapter_url,
                                     locked=bool(row.get('locked')),
                                     source_urls={'detail_url': detail_url,
                                                  'chapter_url': chapter_url}))
        return result

    def get_comic_detail(self, comic_ref):
        detail_url = self._ref_url(comic_ref)
        payload = self._http_nuxt(detail_url)
        if payload:
            try:
                data = payload['data'][0]
                topic = data.get('topicInfo') or {}
                rows = data.get('comics') or data.get('comicList') or []
                chapters = self._row_chapters(rows, detail_url)
                if chapters:
                    title = self._text(topic.get('title'))
                    cover_url = str(topic.get('vertical_image_url') or topic.get('cover_image_url') or '')
                    author = self._text((topic.get('user') or {}).get('nickname'))
                    tags = topic.get('tags') or []
                    tags = [self._text(tag.get('name') if isinstance(tag, dict) else tag) for tag in tags]
                    tags = [tag for tag in tags if tag]
                    return ComicDetail(site_id=self._site_id(), comic_ref=comic_ref, title=title,
                                       cover=ImageRef(url=cover_url, referer=self.SITE_URL) if cover_url else None,
                                       cover_url=cover_url, detail_url=detail_url, author=author,
                                       description=self._text(topic.get('description')),
                                       status=self._text(topic.get('update_status')), tags=tags,
                                       chapters=chapters,
                                       source_urls={'detail_url': detail_url, 'cover_url': cover_url})
            except (KeyError, IndexError, TypeError, AttributeError):
                pass
        tab = self._tab_for_url(detail_url)
        if tab is None:
            raise BrowseError('DETAIL', '快看详情页需要浏览器会话')
        title = ''
        cover_url = ''
        try:
            heading = tab.ele('//h1[1] | //h2[1]', timeout=1)
            title = self._text(heading.text) if heading is not None else ''
        except Exception:
            pass
        if not title:
            try:
                page_title = self._text(getattr(tab, 'title', '') or '')
                title = page_title.split('漫画｜')[0].split('|')[0].strip() if page_title else ''
            except Exception:
                pass
        try:
            cover_url = self.get_cover_image(tab) or ''
        except Exception:
            pass
        description = ''
        tags = []
        try:
            description = self._text(tab.ele('//*[contains(@class, "description") or contains(@class, "intro")][1]', timeout=1).text)
            tags = [self._text(item.text) for item in tab.eles('//*[contains(@class, "tag")]', timeout=1) if self._text(item.text)]
        except Exception:
            pass
        chapters = self._nuxt_chapters(tab, detail_url)
        if not chapters:
            chapters = self._all_chapter_refs(tab, detail_url)
        return ComicDetail(site_id=self._site_id(), comic_ref=comic_ref, title=title,
                           cover=ImageRef(url=cover_url, referer=self.SITE_URL) if cover_url else None,
                           cover_url=cover_url, detail_url=detail_url,
                           description=description, tags=tags, chapters=chapters,
                           source_urls={'detail_url': detail_url, 'cover_url': cover_url})

    def get_chapter_images(self, chapter_ref):
        chapter_url = self._ref_url(chapter_ref)
        urls = []
        try:
            fetch = getattr(self.ctx, 'fetch_html', None)
            if fetch:
                content = fetch(chapter_url, mode='http')
                if isinstance(content, bytes):
                    content = content.decode('utf-8', errors='replace')
                if content:
                    payload = self._parse_nuxt(content)
                    if payload:
                        try:
                            info = payload['data'][0].get('comicInfo') or {}
                            for item in info.get('comicImages') or []:
                                value = str((item or {}).get('url') or '').strip()
                                if value.startswith(('http://', 'https://')) and value not in urls:
                                    urls.append(value)
                        except (KeyError, IndexError, TypeError, AttributeError):
                            pass
                if content and not urls:
                    document = lxml_html.fromstring(str(content))
                    for image in document.xpath('//div[contains(@class, "img-box")]//img'):
                        value = (image.get('data-src') or image.get('src') or '').strip()
                        if value.startswith(('http://', 'https://')) and value not in urls:
                            urls.append(value)
        except Exception:
            urls = []
        if not urls:
            tab = self._tab_for_url(chapter_url)
            if tab is None:
                raise BrowseError('IMAGES', '快看章节页需要浏览器会话')
            try:
                count = len(tab.eles(self.locators['chapter_image_parent'], timeout=3))
                urls = self.get_chapter_image_urls(tab, count)
            except Exception as exc:
                raise BrowseError('IMAGES', '快看章节图片解析失败') from exc
        images = [ImageRef(url=url, kind='http', referer=chapter_url,
                           source_urls={'chapter_url': chapter_url, 'image_url': url})
                  for url in urls]
        return ChapterImages(site_id=self._site_id(), chapter_ref=chapter_ref,
                             images=images, total=len(images), preview_supported=True,
                             source_urls={'chapter_url': chapter_url})

    # ==================== 通用接口 ====================

    def _search_topic_id_by_api(self, comic_name):
        """调快看官方搜索API定位作品ID（桌面搜索无结果时回退）

        Returns:
            topic_id(int) 或 None
        """
        try:
            resp = requests.get(
                self._SEARCH_API,
                params={'q': comic_name, 'page': 1, 'size': 10},
                headers={'User-Agent': self._PC_UA},
                timeout=15)
            if resp.status_code != 200:
                print(f"搜索API请求失败: HTTP {resp.status_code}")
                return None
            data = resp.json()
        except Exception as e:
            print(f"搜索API请求异常: {e}")
            return None

        hits = data.get('hits') or []
        if not hits:
            print(f"搜索API未找到 '{comic_name}' 相关漫画")
            return None

        # 优先标题完全匹配，其次包含关系，最后取第一个结果
        def _first_hit(matcher):
            for h in hits:
                if matcher((h.get('title') or '').strip()):
                    return h
            return None

        hit = (_first_hit(lambda t: t == comic_name)
               or _first_hit(lambda t: comic_name in t or t in comic_name)
               or hits[0])
        topic_id = hit.get('id') or hit.get('topic_id')
        print(f"搜索到漫画: {hit.get('title')} (作品ID: {topic_id})")
        return topic_id

    def search_comic(self, comic_name, comic_id=None):
        # 按ID下载：直接打开桌面端web详情页（新版链接为 /web/topic/{id}）
        if comic_id:
            url = f"https://www.kuaikanmanhua.com/web/topic/{comic_id}"
            print(f"正在通过ID访问漫画: {url}")
            tab = self.crawler.page.new_tab(url)
            return tab, comic_name

        # 1) 桌面搜索：搜索结果链接为 /web/topic/{id} 新格式（旧 /comic/{id} 已废弃）
        search_url = f"https://www.kuaikanmanhua.com/sou/{comic_name}"
        print(f"正在搜索漫画: {comic_name}")
        print(f"搜索URL: {search_url}")
        
        self.crawler.tab.get(search_url)
        
        if self.crawler.login_mode:
            if self.crawler.has_saved_cookies():
                self.crawler.load_cookies()
                self.crawler.tab.refresh()
                time.sleep(1)
        
        time.sleep(2)
        
        # 优先用固定xpath定位第一个搜索结果（改版后搜索结果区结构稳定）
        href = None
        try:
            result_ele = self.crawler.tab.ele(self.locators['search_result'], timeout=5)
            if result_ele:
                href = result_ele.attr('href')
        except Exception:
            href = None
        if not href:
            # 兜底：JS匹配 /web/topic/ 链接（需含可见文本，排除导航/推荐位）
            href = self.crawler.tab.run_js("""
            var links = document.querySelectorAll('a[href*="/web/topic/"]');
            for (var i = 0; i < links.length; i++) {
                var h = links[i].getAttribute('href') || '';
                var t = (links[i].innerText || '').trim();
                if (h && t) return h;
            }
            return null;
            """)
        if href:
            if not href.startswith('http'):
                href = 'https://www.kuaikanmanhua.com' + href
            print(f"搜索结果链接: {href}")
            target_comic_tab = self.crawler.page.new_tab(href)
            return target_comic_tab

        # 2) 搜索无结果（可能快看上无版权/名称不符），回退官方搜索API定位作品ID，
        #    拿到ID后同样打开桌面端web详情页（web与API的topic_id一致）
        print("桌面搜索未找到漫画，改用官方搜索API...")
        topic_id = self._search_topic_id_by_api(comic_name)
        if topic_id:
            url = f"https://www.kuaikanmanhua.com/web/topic/{topic_id}"
            print(f"通过API定位作品，打开详情页: {url}")
            tab = self.crawler.page.new_tab(url)
            if tab:
                return tab

        raise Exception(f"搜索 '{comic_name}' 未找到漫画。请检查名称是否正确，或改用漫画ID下载。")
    
    def _count_all_chapters(self, target_comic_tab):
        """点击遍历每个分组按钮，累计各组的章节数得到总章数

        快看章节列表一次只渲染50章（最后一组可能不足50），
        仅统计可见组会漏掉后续章节。遍历后切回第1组，避免影响后续下载流程。
        """
        total = 0
        group_index = 1
        while True:
            try:
                group_buttons = target_comic_tab.eles(self.locators['chapter_group_button'], timeout=2)
            except Exception:
                break
            if group_index > len(group_buttons):
                break  # 已遍历完所有分组
            if not self.click_chapter_group(target_comic_tab, group_index):
                raise BrowseError('CHAPTER_GROUPS', '无法切换到快看章节分组 %d' % group_index)
            try:
                chapter_eles = target_comic_tab.eles(self.locators['chapter_list'], timeout=2)
            except Exception as exc:
                raise BrowseError('CHAPTER_GROUPS', '无法读取快看章节分组 %d' % group_index) from exc
            count = len(chapter_eles)
            if count <= 0:
                raise BrowseError('CHAPTER_GROUPS', '快看章节分组 %d 为空' % group_index)
            total += count
            if count < self.group_size:
                break  # 最后一组不足50章
            group_index += 1
        # 切回第1组，保证后续 collect_chapters_images 从正确分组开始
        self.click_chapter_group(target_comic_tab, 1)
        return total

    def get_chapter_count(self, target_comic_tab):
        # 只数可见组会漏掉后续章节（每组仅渲染50章），
        # 必须遍历点击所有分组累计；结果缓存避免重复点击（结果0不缓存，
        # 以便页面未加载完成时由上层稳定性校验重试）
        if self._desktop_total:
            return self._desktop_total
        total = self._count_all_chapters(target_comic_tab)
        if total > 0:
            self._desktop_total = total
        return total

    def get_cover_image(self, target_comic_tab):
        try:
            # 主封面 img[3] 的URL在 src 属性（data-src 为空、display:none 的懒加载图）
            cover_ele = target_comic_tab.ele(self.locators['cover_image'], timeout=2)
            coverimg_url = cover_ele.attr('src') if cover_ele is not None else None
            # 兜底：主封面src为空时用缩略封面 img[2] 的 data-src
            if not is_normal_url(coverimg_url):
                coverimg_xpath = self.locators['cover_image'].replace('img[3]', 'img[2]')
                fallback_ele = target_comic_tab.ele(coverimg_xpath, timeout=2)
                coverimg_url = fallback_ele.attr(self.image_attr) if fallback_ele is not None else None
            if is_normal_url(coverimg_url):
                print(f"封面图片URL: {coverimg_url}")
                return coverimg_url
            print('获取封面图片失败: 未找到有效封面')
            return None
        except Exception as e:
            print(f"获取封面图片失败: {e}")
            return None
    
    def get_chapter_image_urls(self, chapter_tab, max_img_num):
        herf_list = []
        
        for num in range(1, max_img_num + 1):
            try:
                img_xpath = self.locators['chapter_image'].replace("num", str(num))
                img_ele = chapter_tab.ele(img_xpath, timeout=3)
                herf = img_ele.attr(self.image_attr)
                
                if is_normal_url(herf):
                    print(f"第{num}张图片: {herf}")
                    herf_list.append(herf)
                else:
                    print(f"第{num}张图片URL无效: {herf}")
                    
            except Exception as e:
                print(f"获取第{num}张图片时出错: {e}")
        
        return herf_list
    
    def collect_chapter_images(self, chapter_info, max_wait_time=3):
        chapter_num = chapter_info['chapter_num']
        chapter_tab = chapter_info['tab']
        
        print(f"正在处理章节{chapter_num}")
        
        try:
            time.sleep(1)
            
            start_time = time.time()
            retry_count = 0
            max_retries = 3
            max_img_num = 0
            
            while retry_count <= max_retries:
                img_elements = chapter_tab.eles(self.locators['chapter_image_parent'])
                max_img_num = len(img_elements)
                
                if max_img_num > 0:
                    print(f"章节{chapter_num}检测到{max_img_num}张图片")
                    break
                
                elapsed = time.time() - start_time
                if elapsed >= max_wait_time:
                    if retry_count < max_retries:
                        retry_count += 1
                        print(f"章节{chapter_num} ⚠️ {max_wait_time}秒内未检测到图片，第{retry_count}次重新加载页面...")
                        chapter_tab.refresh()
                        time.sleep(1)
                        start_time = time.time()
                    else:
                        print(f"章节{chapter_num} ✗ 已达到最大重试次数({max_retries})，仍未检测到图片")
                        chapter_tab.close()
                        return {
                            'chapter_num': chapter_num,
                            'herf_list': []
                        }
                else:
                    time.sleep(0.5)
            
            herf_list = self.get_chapter_image_urls(chapter_tab, max_img_num)
            
        except Exception as e:
            print(f"处理章节{chapter_num}时出错: {e}")
            herf_list = []
        
        chapter_tab.close()
        
        return {
            'chapter_num': chapter_num,
            'title': chapter_info.get('title', ''),
            'herf_list': herf_list
        }
    
    def click_chapter_group(self, target_comic_tab, group_index):
        """点击分组按钮并验证切换成功（检查active状态，最多重试3次）

        快看章节列表按50章一组分页，页面所有分组按钮常驻DOM，
        点击后Vue即时切换active样式并重渲染列表。仅"点击"不校验的话，
        元素被遮挡/点击落空时列表不会切换，后续会读到错误的章节。
        """
        try:
            group_button_xpath = f"{self.locators['chapter_group_button']}[{group_index}]"
            # 该组的期望active文案，如第2组 -> "51 - 100"
            start = (group_index - 1) * self.group_size + 1
            expected = f"{start} - {start + self.group_size - 1}"

            def get_active_text():
                try:
                    # 注意：必须用 XPath 1.0 的 contains()，@class*='active' 是
                    # XPath 2.0 语法，DrissionPage 底层 lxml 不支持会找不到元素
                    active_btn = target_comic_tab.ele(
                        f"{self.locators['chapter_group_button']}[contains(@class, 'active')]",
                        timeout=1)
                    return ' '.join((active_btn.text or '').split())
                except Exception:
                    return None

            # 当前已是目标组则直接成功
            active_text = get_active_text()
            if active_text == expected or (active_text and active_text.startswith('%d -' % start)):
                return True

            for attempt in range(3):
                group_button = target_comic_tab.ele(group_button_xpath, timeout=5)
                group_button.click()
                # 等待active状态切换到该组（点击后Vue约几十毫秒内完成切换）
                for _ in range(10):  # 最多等5秒
                    time.sleep(0.5)
                    active_text = get_active_text()
                    if active_text == expected or (active_text and active_text.startswith('%d -' % start)):
                        print(f"点击第{group_index}组按钮成功 ({expected})")
                        return True
            print(f"点击第{group_index}组按钮失败：未能切换到 {expected}")
            return False
        except Exception as e:
            print(f"点击第{group_index}组按钮失败: {e}")
            return False
    
    def collect_chapters_images(self, target_comic_tab, chapter_start=1, chapter_end=0, max_threads=3, progress_callback=None):
        print(f"设置最大同时收集线程数: {max_threads}")

        chapter_eles = target_comic_tab.eles(self.locators['chapter_list'])
        # 总数用 get_chapter_count 的缓存值（遍历全部分组统计的真实总数），
        # 而不是当前可见组数量（可见组最多只有50章，会让后续分组全部丢失）
        all_chapters_num = self.get_chapter_count(target_comic_tab)
        print(f"总章节数: {all_chapters_num}")
        
        actual_start = max(chapter_start, 1)
        actual_end = min(chapter_end, all_chapters_num) if chapter_end > 0 else all_chapters_num
        
        if actual_start > all_chapters_num:
            print(f"起始章节 {actual_start} 超过总章节数 {all_chapters_num}")
            return []
        
        actual_comic_num = actual_end
        print(f"将下载第 {actual_start}-{actual_end} 章，共 {actual_end - actual_start + 1} 章")

        all_chapters_data = []
        current_chapter = actual_start

        while current_chapter <= actual_comic_num:
            group_index = (current_chapter - 1) // self.group_size + 1
            if not self.click_chapter_group(target_comic_tab, group_index):
                raise BrowseError('CHAPTER_GROUPS', '无法切换到快看章节分组 %d' % group_index)

            # 等待分组列表渲染完成（点击切换后Vue重渲染，正常情况下毫秒级完成）
            chapters_in_group = 0
            for _ in range(10):
                chapter_eles = target_comic_tab.eles(self.locators['chapter_list'])
                chapters_in_group = len(chapter_eles)
                if chapters_in_group > 0:
                    break
                time.sleep(0.5)
            if chapters_in_group <= 0:
                raise BrowseError('CHAPTER_GROUPS', '快看章节分组 %d 为空' % group_index)

            group_end = min(current_chapter + max_threads - 1, actual_comic_num)
            group_end = min(group_end, current_chapter + chapters_in_group - 1)
            
            print(f"\n处理章节范围: {current_chapter}-{group_end}")

            batch_chapters_info = []
            for num in range(current_chapter, group_end + 1):
                try:
                    chapter_index_in_group = (num - 1) % self.group_size + 1
                    chapter_xpath = f"{self.locators['chapter_list']}[{chapter_index_in_group}]"
                    chapter_ele = target_comic_tab.ele(chapter_xpath)
                    chapter_title = ' '.join((chapter_ele.text or '').split())
                    chapter_tab = chapter_ele.click.for_new_tab()

                    batch_chapters_info.append({
                        'chapter_num': num,
                        'title': chapter_title,
                        'tab': chapter_tab
                    })

                    print(f"打开第{num}章节")

                except Exception as e:
                    print(f"打开第{num}章节时出错: {e}")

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

            # 按章节号排序，保证输出顺序稳定（与线程完成顺序无关）
            results.sort(key=lambda r: r['chapter_num'])
            all_chapters_data.extend(results)
            for _ in results:
                if progress_callback:
                    progress_callback()
            current_chapter = group_end + 1

        return all_chapters_data
