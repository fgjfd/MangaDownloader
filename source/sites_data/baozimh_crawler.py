# 登录要求：无需登录
# Cookie 支持：不需要 Cookie
# 登录说明：免登录即可浏览、搜索；章节图片通过公开接口与本地解码获取，无需登录
import base64
import json
import time
import re
import threading
from html import unescape
from urllib.parse import quote_plus, urljoin, urlparse

from lxml import html

from utils import is_normal_url
from server.plugin_base import BrowseError, SitePlugin
from server.models import ChapterImages, ChapterRef, ComicDetail, ComicSummary, HomeFeed, HomeItem, HomeSection, ImageRef, PageResult
from server.refs import decode_ref, encode_ref


class _HtmlChapterTab:
    """Small adapter allowing the legacy image parser to handle static HTML."""

    def __init__(self, content, url='https://baozimh.org/'):
        self.html = content
        self.url = url

# 站点登录标注：REQUIRES_LOGIN=False；SUPPORTS_COOKIE_INPUT=False；免登录可用；章节图片由页面 JS 解码，无需填写 Cookie

class BaozimhCrawler(SitePlugin):
    """小包子漫画爬虫 (baozimh.org)"""

    # 站点元数据
    SITE_NAME = '小包子'
    SITE_URL = 'https://baozimh.org/'

    CATEGORIES = [
        {'id': 'rexue', 'name': '热血', 'url': 'https://baozimh.org/manga-tag/rexue'},
        {'id': 'xuanhuan', 'name': '玄幻', 'url': 'https://baozimh.org/manga-tag/xuanhuan'},
        {'id': 'lianai', 'name': '恋爱', 'url': 'https://baozimh.org/manga-tag/lianai'},
        {'id': 'chuanyue', 'name': '穿越', 'url': 'https://baozimh.org/manga-tag/chuanyue'},
        {'id': 'xitong', 'name': '系统', 'url': 'https://baozimh.org/manga-tag/xitong'},
        {'id': 'fuchou', 'name': '复仇', 'url': 'https://baozimh.org/manga-tag/fuchou'},
        {'id': 'danvzhu', 'name': '大女主', 'url': 'https://baozimh.org/manga-tag/danvzhu'},
        {'id': 'kr', 'name': '韩漫', 'url': 'https://baozimh.org/manga-genre/kr'},
        {'id': 'cn', 'name': '国漫', 'url': 'https://baozimh.org/manga-genre/cn'},
        {'id': 'jp', 'name': '日漫', 'url': 'https://baozimh.org/manga-genre/jp'},
    ]
    CATEGORY_CONFIG = {'mode': 'http', 'link_contains': ['/manga/'], 'exclude_contains': ['/manga-genre/', '/manga-tag/', '/chapterlist/']}
    REQUIRES_LOGIN = False
    SUPPORTS_COOKIE_INPUT = False
    # 登录说明：免登录可用；章节图片由页面 JS 解码，无需填写 Cookie
    LOGIN_NOTE = "免登录可用"
    # 全部浏览与下载接口均可通过 HTTP 请求完成，无需浏览器。
    NEEDS_BROWSER = False
    HOME_MODE = 'recommendations'
    HEALTH_PROBE_KEYWORD = '海贼王'

    # 站点配置
    CONFIG = {
        'site_url': 'https://baozimh.org/',
        'locators': {
            'search_result': 'xpath:/html/body/main/div/div[4]/div[1]/a',
            'cover_image': 'xpath:/html/body/main/div[2]/div[2]/div[1]/div/div[1]/div[1]/div/div/img',
            'chapter_list_link': 'xpath:/html/body/main/div[2]/div[2]/div[2]/div[1]/div[5]/a',
        },
        'image_attr': 'data-src',
        'chapter_group_size': None,
        'image_referer': 'https://baozimh.org/',
    }

    def __init__(self, crawler):
        super().__init__(crawler)
        self.crawler = crawler
        self.locators = crawler.locators
        self.image_attr = crawler.image_attr
        self._cached_chapter_urls = None  # 缓存章节列表，避免重复请求

    @staticmethod
    def _absolute(base, value):
        if not value:
            return ''
        url = urljoin(base, value.strip())
        return url if urlparse(url).scheme in ('http', 'https') else ''

    @staticmethod
    def _ref_url(value):
        try:
            return decode_ref(value)
        except (TypeError, ValueError):
            return value if isinstance(value, str) and urlparse(value).scheme in ('http', 'https') else ''

    def _fetch_html(self, url, mode='http'):
        fetcher = getattr(self.ctx, 'fetch_html', None)
        if callable(fetcher):
            return fetcher(url, mode=mode)
        self.crawler.tab.get(url)
        return self.crawler.tab.html

    @staticmethod
    def _document(content):
        if isinstance(content, bytes):
            content = content.decode('utf-8', errors='replace')
        return html.fromstring(str(content or '<html></html>'))

    @staticmethod
    def _node_text(node):
        return re.sub(r'\s+', ' ', unescape(''.join(node.itertext()))).strip()

    def _card(self, anchor, base, home_url):
        href = anchor.get('href', '')
        detail_url = self._absolute(base, href)
        parsed = urlparse(detail_url)
        if not detail_url or parsed.netloc not in ('baozimh.org', 'www.baozimh.org') or not parsed.path.startswith('/manga/'):
            return None
        image = anchor.xpath('.//img[1]')
        image = image[0] if image else None
        title = (image.get('alt', '').strip() if image is not None else '') or self._node_text(anchor)
        if not title:
            return None
        cover = ''
        if image is not None:
            cover = self._absolute(base, image.get('src') or image.get('data-src') or '')
        cover_ref = ImageRef(url=cover, referer=self.CONFIG.get('image_referer')) if cover else None
        return HomeItem(title=title, comic_ref=encode_ref(detail_url), detail_url=detail_url,
                        cover=cover_ref, cover_url=cover,
                        source_urls={'home_url': home_url, 'detail_url': detail_url, 'cover_url': cover})

    def get_home_feed(self, page=1):
        url = self.SITE_URL
        try:
            document = self._document(self._fetch_html(url))
            items = []
            seen = set()
            for anchor in document.xpath('//a[starts-with(@href, "/manga/") or starts-with(@href, "https://baozimh.org/manga/") or starts-with(@href, "https://www.baozimh.org/manga/")]'):
                item = self._card(anchor, url, url)
                if item is not None and item.detail_url not in seen:
                    seen.add(item.detail_url)
                    items.append(item)
            section = HomeSection(id='recommendations', title='推荐', layout='grid', items=items,
                                  source_urls={'home_url': url})
            return HomeFeed(site_id=self._site_id(), home_url=url, status='ok', sections=[section],
                            source_urls={'home_url': url})
        except Exception as exc:
            print('解析小包子首页失败: %s' % exc)
            return HomeFeed(site_id=self._site_id(), home_url=url, status='search_only', sections=[],
                            notice='首页推荐解析失败，可直接搜索漫画', source_urls={'home_url': url})

    def search_comics(self, keyword, page=1):
        url = 'https://baozimh.org/s?q=%s' % quote_plus(keyword)
        document = self._document(self._fetch_html(url))
        items = []
        seen = set()
        for anchor in document.xpath('//a[starts-with(@href, "/manga/") or starts-with(@href, "https://baozimh.org/manga/") or starts-with(@href, "https://www.baozimh.org/manga/")]'):
            item = self._card(anchor, url, url)
            if item is not None and item.detail_url not in seen:
                seen.add(item.detail_url)
                items.append(ComicSummary(site_id=self._site_id(), comic_ref=item.comic_ref, title=item.title,
                                          cover=item.cover, cover_url=item.cover_url, detail_url=item.detail_url,
                                          source_urls=item.source_urls))
        return PageResult(site_id=self._site_id(), items=items, page=page, source_url=url,
                          source_urls={'search_url': url})

    def _chapter_entries_from_document(self, document, base):
        entries = []
        seen = set()
        for anchor in document.xpath('//a[@href]'):
            href = anchor.get('href', '')
            if '/chapterlist/' in href or not re.search(r'/manga/[^/]+/[^/?#]+', href):
                continue
            chapter_url = self._absolute(base, href)
            title = self._best_title(anchor.get('title'), anchor.get('aria-label'), self._node_text(anchor))
            if not chapter_url or not title or chapter_url in seen:
                continue
            seen.add(chapter_url)
            entries.append({'num': len(entries) + 1, 'url': chapter_url, 'title': title})
        return entries

    def _chapter_refs(self, entries, detail_url):
        return [ChapterRef(chapter_ref=encode_ref(item['url']), index=index, title=item.get('title') or '第%d章' % index,
                           url=item['url'], source_urls={'detail_url': detail_url, 'chapter_url': item['url']})
                for index, item in enumerate(entries, 1)]

    def _chapter_entries_from_api(self, detail_url):
        """Read the full chapter list from the site's public v2 API."""
        match = re.search(r'/manga/([^/?#]+)', detail_url or '')
        if not match:
            return []
        slug = match.group(1)
        try:
            import json
            chapterlist_url = 'https://baozimh.org/chapterlist/%s/' % slug
            chapterlist_html = self._fetch_html(chapterlist_url)
            mid_match = re.search(r'data-mid=["\'](\d+)["\']', chapterlist_html or '')
            if not mid_match:
                return []
            mid = mid_match.group(1)
            api_url = 'https://v2.apikk.top/api/manga/get?mid=%s&mode=all' % mid
            body = json.loads(self._fetch_html(api_url))
            data = body.get('data', {}) if isinstance(body, dict) else {}
            manga_slug = data.get('slug') or slug
            chapters = data.get('chapters') or []
            entries = []
            for chapter in chapters:
                attrs = chapter.get('attributes', {}) if isinstance(chapter, dict) else {}
                chapter_slug = attrs.get('slug', '')
                if not chapter_slug:
                    continue
                entries.append({
                    'num': len(entries) + 1,
                    'url': 'https://baozimh.org/manga/%s/%s' % (manga_slug, chapter_slug),
                    'title': self._best_title(attrs.get('title'), attrs.get('name'), '第%d话' % (len(entries) + 1)),
                })
            return entries
        except Exception as exc:
            print('从API获取小包子章节失败: %s' % exc)
            return []

    def get_comic_detail(self, comic_ref):
        detail_url = self._ref_url(comic_ref)
        document = self._document(self._fetch_html(detail_url))
        title = ''
        title_nodes = document.xpath('//main//h1[1] | //h1[1] | //title[1]')
        if title_nodes:
            title = self._node_text(title_nodes[0])
        cover = ''
        og_images = document.xpath('//meta[@property="og:image"]/@content')
        if og_images:
            candidate = self._absolute(detail_url, og_images[0])
            if candidate and 'logo' not in candidate.lower():
                cover = candidate
        if not cover:
            for node in document.xpath('//main//img | //img'):
                candidate = self._absolute(detail_url, node.get('src') or node.get('data-src') or '')
                alt = (node.get('alt') or '').lower()
                classes = (node.get('class') or '').lower()
                if not candidate or candidate.startswith('data:'):
                    continue
                if 'logo' in candidate.lower() or alt == 'logo' or 'logo' in alt:
                    continue
                if 'ad/' in candidate.lower() or '/ad/' in candidate.lower():
                    continue
                cover = candidate
                break
        description_nodes = document.xpath('//*[contains(@class, "description") or contains(@class, "synopsis")][1]')
        description = self._node_text(description_nodes[0]) if description_nodes else ''
        tags = [self._node_text(node) for node in document.xpath('//a[contains(@href, "/manga-tag/")]')]
        entries = self._chapter_entries_from_document(document, detail_url)
        api_entries = self._chapter_entries_from_api(detail_url)
        if api_entries:
            entries = api_entries
        elif not entries and hasattr(getattr(self.crawler, 'tab', None), 'run_js'):
            entries = self._get_chapter_urls_from_page(self.crawler.tab)
        return ComicDetail(site_id=self._site_id(), comic_ref=comic_ref, title=title, cover_url=cover,
                           cover=ImageRef(url=cover, referer=self.CONFIG.get('image_referer')) if cover else None,
                           detail_url=detail_url, description=description, tags=tags,
                           chapters=self._chapter_refs(entries, detail_url),
                           source_urls={'detail_url': detail_url, 'cover_url': cover})

    @staticmethod
    def _image_urls_from_document(document, base):
        result = []
        for image in document.xpath('//img[@data-src or @src]'):
            value = image.get('data-src') or image.get('src')
            url = urljoin(base, value) if value else ''
            lowered = url.lower()
            if (url and is_normal_url(url) and url not in result and
                    'logo' not in lowered and '/ad/' not in lowered and
                    'g-mh-lite' not in lowered and 'monotag' not in lowered):
                result.append(url)
        return result

    def _browser_image_urls(self, chapter_url):
        """Render the JS chapter reader and read the decoded real image URLs."""
        tab = getattr(self.ctx, 'tab', None)
        if tab is None or not hasattr(tab, 'run_js') or not hasattr(tab, 'get'):
            return []
        try:
            tab.get(chapter_url)
        except Exception:
            return []
        js = """
        var nodes = document.querySelectorAll('#chapcontent img[data-path], #chapcontent img[data-src], #chapcontent img[src]');
        var out = [];
        for (var i = 0; i < nodes.length; i++) {
            var n = nodes[i];
            var v = n.getAttribute('data-src') || n.getAttribute('src') || '';
            if (v && v.indexOf('data:') !== 0) { out.push(v); }
        }
        return out;
        """
        for _ in range(30):
            try:
                values = tab.run_js(js, timeout=5)
            except Exception:
                values = None
            if not isinstance(values, list):
                return []
            cleaned = []
            for value in values:
                url = urljoin(chapter_url, str(value or '').strip())
                lowered = url.lower()
                if (is_normal_url(url) and url not in cleaned and
                        'logo' not in lowered and 'g-mh-lite' not in lowered and 'monotag' not in lowered):
                    cleaned.append(url)
            if cleaned:
                return cleaned
            time.sleep(0.5)
        return []

    _IMAGE_API = 'https://v2.apikk.top/api/v2/chapter/getinfo'
    _CDN_HOSTS = {2: 'https://c-nd2-1.6wm.top', 'default': 'https://c-nd3-1.6wm.top'}
    _ALT_ALPHABET = '_-9876543210abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ'
    _STD_ALPHABET = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'

    @classmethod
    def _decode_images_payload(cls, encoded):
        """Decode the obfuscated chapter image list returned by the public API."""
        if not isinstance(encoded, str) or not encoded.startswith('J7r') or not encoded.endswith('nQ'):
            raise BrowseError('PARSE_EMPTY', '小包子章节图片数据格式无效')
        middle = encoded[3:-2]
        diff = len(middle) - 5
        if diff <= 0:
            raise BrowseError('PARSE_EMPTY', '小包子章节图片数据长度不足')
        base, rem = divmod(diff, 3)
        a_len = base + (1 if rem == 2 else 0)
        b_len = base + (1 if rem else 0)
        c_len = base
        seg_a = middle[:a_len]
        delim_a = middle[a_len:a_len + 2]
        seg_b = middle[a_len + 2:a_len + 2 + b_len]
        delim_b = middle[a_len + 2 + b_len:a_len + 2 + b_len + 3]
        seg_c = middle[a_len + 2 + b_len + 3:]
        if delim_a != 'kD' or delim_b != 'W4s' or len(seg_c) != c_len:
            raise BrowseError('PARSE_EMPTY', '小包子章节图片数据分隔符无效')
        combined = seg_c + seg_a + seg_b
        chunks = []
        for start in range(0, len(combined), 7):
            chunk = combined[start:start + 7]
            if (start // 7) % 2 == 1:
                chunk = chunk[::-1]
            chunks.append(chunk)
        try:
            mapped = ''.join(cls._STD_ALPHABET[cls._ALT_ALPHABET.index(ch)] for ch in ''.join(chunks))
            raw = base64.urlsafe_b64decode(mapped + '=' * ((-len(mapped)) % 4))
            payload = json.loads(raw.decode('utf-8'))
        except (ValueError, TypeError, UnicodeDecodeError) as exc:
            raise BrowseError('PARSE_EMPTY', '小包子章节图片数据解码失败') from exc
        rows = payload if isinstance(payload, list) else (payload.get('images') if isinstance(payload, dict) else [])
        parsed = []
        for index, item in enumerate(rows or [], 1):
            if isinstance(item, str):
                url, order = item, index
            elif isinstance(item, dict):
                url = item.get('url') or item.get('src') or ''
                try:
                    order = int(item.get('order') or index)
                except (TypeError, ValueError):
                    order = index
            else:
                continue
            if url:
                parsed.append((order, str(url)))
        parsed.sort(key=lambda pair: pair[0])
        return [url for _order, url in parsed]

    def _fetch_chapter_image_urls(self, chapter_url):
        document = self._document(self._fetch_html(chapter_url))
        nodes = document.xpath('//*[@id="chapterContent"]')
        if not nodes:
            raise BrowseError('PARSE_EMPTY', '小包子章节页面缺少图片配置')
        ms = str(nodes[0].get('data-ms') or '').strip()
        cs = str(nodes[0].get('data-cs') or '').strip()
        if not ms or not cs:
            raise BrowseError('PARSE_EMPTY', '小包子章节页面缺少图片参数')
        api_url = '%s?m=%s&c=%s' % (self._IMAGE_API, ms, cs)
        try:
            body = json.loads(self._fetch_html(api_url))
        except (TypeError, ValueError) as exc:
            raise BrowseError('PARSE_EMPTY', '小包子章节图片接口返回无效数据') from exc
        info = ((body.get('data') or {}).get('info') or {}) if isinstance(body, dict) else {}
        images_obj = info.get('images') or {}
        if isinstance(images_obj, dict):
            encoded = images_obj.get('images')
            try:
                line = int(images_obj.get('line') or 1)
            except (TypeError, ValueError):
                line = 1
        else:
            encoded = images_obj
            line = 1
        paths = self._decode_images_payload(encoded)
        if not paths:
            raise BrowseError('NO_IMAGES', '小包子章节没有可用图片')
        host = self._CDN_HOSTS.get(line, self._CDN_HOSTS['default'])
        return [url if url.startswith(('http://', 'https://')) else host + url for url in paths], api_url

    def get_chapter_images(self, chapter_ref):
        chapter_url = self._ref_url(chapter_ref)
        urls, api_url = self._fetch_chapter_image_urls(chapter_url)
        referer = self.CONFIG.get('image_referer') or 'https://baozimh.org/'
        images = [ImageRef(url=url, referer=referer, kind='http', source_urls={'chapter_url': chapter_url, 'image_url': url}) for url in urls]
        return ChapterImages(site_id=self._site_id(), chapter_ref=chapter_ref, images=images,
                             total=len(images), preview_supported=True,
                             source_urls={'chapter_url': chapter_url, 'api_url': api_url,
                                          'image_urls': urls})

    def get_cover_image(self, target_comic_tab):
        """封面图片 - 等待加载后获取src"""
        try:
            img_ele = target_comic_tab.ele(self.locators['cover_image'], timeout=15)
            cover_url = img_ele.attr('src')
            if not cover_url:
                cover_url = target_comic_tab.run_js('return document.querySelector("main img.object-cover")?.src')
            print(f"封面图片URL: {cover_url}")
            return cover_url
        except Exception as e:
            print(f"获取封面图片失败: {e}")
            return None

    def search_comic(self, comic_name, comic_id=None):
        search_url = f"https://baozimh.org/s?q={comic_name}"
        print(f"正在搜索漫画: {comic_name}")
        print(f"搜索URL: {search_url}")

        self.crawler.tab.get(search_url)
        time.sleep(2)

        result_ele = self.crawler.tab.ele(self.locators['search_result'], timeout=10)
        href = result_ele.attr('href')
        print(f"搜索结果链接: {href}")

        target_comic_tab = self.crawler.page.new_tab(href)
        return target_comic_tab

    def _wait_allchapters_ready(self, timeout=15):
        """等待章节目录页#allchapters元素渲染完成（懒加载，可能晚于导航完成）"""
        js = "return !!document.getElementById('allchapters');"
        waited = 0.0
        while waited < timeout:
            try:
                if self.crawler.tab.run_js(js, timeout=5):
                    return True
            except Exception:
                pass
            time.sleep(0.5)
            waited += 0.5
        return False

    def _fetch_chapters_via_api(self, target_comic_tab):
        """用run_js执行fetch请求获取章节列表（无头模式下Alpine.js不渲染DOM，需用API）"""
        try:
            # 获取章节目录页URL
            chapterlist_url = target_comic_tab.url
            if '/chapterlist/' not in chapterlist_url:
                # 不在章节目录页，先找链接导航
                chapterlist_link = target_comic_tab.ele(self.locators['chapter_list_link'], timeout=5)
                if chapterlist_link:
                    chapterlist_url = chapterlist_link.attr('href')
                    if chapterlist_url and not chapterlist_url.startswith('http'):
                        chapterlist_url = f"https://baozimh.org{chapterlist_url}"
                else:
                    # 从详情页URL提取manga_slug构造章节目录页URL
                    parts = chapterlist_url.rstrip('/').split('/')
                    manga_slug = parts[-1] if parts else ''
                    chapterlist_url = f"https://baozimh.org/chapterlist/{manga_slug}"

            print(f"导航到章节目录页: {chapterlist_url}")
            self.crawler.tab.get(chapterlist_url)

            # 等待#allchapters就绪（懒加载竞态：未就绪时run_js立即返回
            # "allchapters not found"，导致章节数误判为0）
            if not self._wait_allchapters_ready():
                print("等待#allchapters元素超时，仍尝试fetch")
            time.sleep(1)

            # 用run_js从#allchapters获取mid，再fetch API获取章节列表
            js_code = """
            return new Promise((resolve) => {
                const el = document.getElementById('allchapters');
                if (!el) { resolve(JSON.stringify({error: 'allchapters not found'})); return; }
                const mid = el.getAttribute('data-mid');
                if (!mid) { resolve(JSON.stringify({error: 'data-mid not found'})); return; }
                fetch('https://v2.apikk.top/api/manga/get?mid=' + mid + '&mode=all')
                    .then(r => r.json())
                    .then(data => resolve(JSON.stringify(data)))
                    .catch(e => resolve(JSON.stringify({error: e.message})));
            });
            """
            result = self.crawler.tab.run_js(js_code, as_expr=False, timeout=30)
            if not result:
                print("run_js返回空")
                return []

            import json
            body = json.loads(result)
            if 'error' in body:
                print(f"获取章节列表失败: {body['error']}")
                return []

            data = body.get('data', {})
            manga_slug = data.get('slug', '')
            chapters = data.get('chapters', [])

            # API偶发只返回部分章节（如默认分页大小）时，重试一次fetch
            if 0 < len(chapters) < 10:
                print(f"警告: API仅返回 {len(chapters)} 个章节，疑为部分响应，重试fetch...")
                time.sleep(1.5)
                result = self.crawler.tab.run_js(js_code, as_expr=False, timeout=30)
                if result:
                    try:
                        body = json.loads(result)
                        data = body.get('data', {})
                        manga_slug = data.get('slug', manga_slug)
                        chapters = data.get('chapters', chapters)
                        print(f"重试后API返回 {len(chapters)} 个章节")
                    except Exception:
                        pass

            # API返回章节已按order从旧到新排列
            chapter_urls = []
            for ch in chapters:
                attrs = ch.get('attributes', {})
                slug = attrs.get('slug', '')
                title = attrs.get('title', f"第{len(chapter_urls)+1}章")
                if slug:
                    url = f"https://baozimh.org/manga/{manga_slug}/{slug}"
                    chapter_urls.append({
                        'num': len(chapter_urls) + 1,
                        'url': url,
                        'title': title
                    })

            print(f"从API获取 {len(chapter_urls)} 个章节")
            return chapter_urls
        except Exception as e:
            print(f"从API获取章节列表失败: {e}")
            return []

    def get_chapter_count(self, target_comic_tab):
        """获取章节数 - 用listen监听API获取章节列表"""
        try:
            chapter_urls = self._fetch_chapters_via_api(target_comic_tab)
            self._cached_chapter_urls = chapter_urls
            count = len(chapter_urls)
            print(f"检测到 {count} 个章节")
            return count
        except Exception as e:
            print(f"获取章节数失败: {e}")
        return 0

    def _get_chapter_urls_from_page(self, target_comic_tab):
        """获取章节URL列表，按从旧到新排列"""
        # 优先使用缓存（get_chapter_count已获取过）
        if self._cached_chapter_urls is not None:
            print(f"使用缓存的章节列表: {len(self._cached_chapter_urls)} 个")
            return self._cached_chapter_urls

        chapter_urls = self._fetch_chapters_via_api(target_comic_tab)
        self._cached_chapter_urls = chapter_urls
        print(f"共获取 {len(chapter_urls)} 个章节URL")
        return chapter_urls

    def get_chapter_image_urls(self, chapter_tab):
        """从章节页面提取所有图片URL - xpath遍历方式"""
        herf_list = []

        try:
            if hasattr(chapter_tab, 'html') and chapter_tab.html:
                return self._image_urls_from_document(self._document(chapter_tab.html), getattr(chapter_tab, 'url', 'https://baozimh.org/'))
            time.sleep(2)

            # 1. 先获取图片容器元素，确定数量
            img_containers = chapter_tab.eles('xpath:/html/body/main/section/div/div/div[4]/div/div[1]/div/div', timeout=10)
            total_imgs = len(img_containers)
            print(f"找到 {total_imgs} 个图片容器")

            if total_imgs > 0:
                # 2. 遍历每个容器，获取其中的img
                for i in range(1, total_imgs + 1):
                    try:
                        img_ele = chapter_tab.ele(f'xpath:/html/body/main/section/div/div/div[4]/div/div[1]/div/div[{i}]/img', timeout=5)
                        src = img_ele.attr('data-src')
                        if src and is_normal_url(src):
                            herf_list.append(src)
                        else:
                            print(f"第{i}张图片URL无效: {src}")
                    except Exception as e:
                        print(f"提取第{i}张图片时出错: {e}")

            print(f"共提取 {len(herf_list)} 张图片")

        except Exception as e:
            print(f"提取图片URL失败: {e}")

        return herf_list

    def collect_chapter_images(self, chapter_info, max_wait_time=5):
        chapter_num = chapter_info['chapter_num']
        chapter_url = chapter_info['url']
        main_tab = chapter_info['main_tab']

        print(f"正在处理章节{chapter_num}: {chapter_url}")

        try:
            chapter_tab = main_tab.new_tab(chapter_url)
            time.sleep(2)

            # 等待章节内容加载 - 重试机制
            retry_count = 0
            max_retries = 3

            while retry_count <= max_retries:
                try:
                    img_containers = chapter_tab.eles('xpath:/html/body/main/section/div/div/div[4]/div/div[1]/div/div', timeout=5)
                    if len(img_containers) > 0:
                        print(f"章节{chapter_num}检测到{len(img_containers)}张图片")
                        break
                except:
                    pass

                if retry_count < max_retries:
                    retry_count += 1
                    print(f"章节{chapter_num} 未检测到图片，第{retry_count}次重新加载...")
                    chapter_tab.get(chapter_url)
                    time.sleep(2)
                else:
                    print(f"章节{chapter_num} 已达最大重试次数({max_retries})")
                    chapter_tab.close()
                    return {
                        'chapter_num': chapter_num,
                        'title': chapter_info.get('title', ''),
                        'herf_list': []
                    }

            herf_list = self.get_chapter_image_urls(chapter_tab)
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

        # 获取章节URL列表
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
        current_chapter = actual_start

        while current_chapter <= actual_end:
            group_end = min(current_chapter + max_threads - 1, actual_end)
            print(f"\n处理章节范围: {current_chapter}-{group_end}")

            batch_chapters_info = []
            for num in range(current_chapter, group_end + 1):
                chapter_url = chapter_urls[num - 1]['url']

                batch_chapters_info.append({
                    'chapter_num': num,
                    'url': chapter_url,
                    'title': chapter_urls[num - 1].get('title', ''),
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
