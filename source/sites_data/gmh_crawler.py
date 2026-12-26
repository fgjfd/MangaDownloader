# 登录要求：无需登录
# Cookie 支持：不需要 Cookie
# 登录说明：免登录即可浏览、搜索；章节图片通过公开接口与本地解码获取，无需登录
import base64
import json
import re
import time
import threading
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus, urljoin

from lxml import html

from server.models import ChapterImages, ChapterRef, ComicDetail, ComicSummary, HomeFeed, HomeItem, HomeSection, ImageRef, PageResult
from server.plugin_base import BrowseError, SitePlugin
from server.refs import decode_ref, encode_ref
from utils import is_normal_url

# 站点登录标注：REQUIRES_LOGIN=False；SUPPORTS_COOKIE_INPUT=False；免登录可用；章节图片需要浏览器 JS 解码，无需填写 Cookie

class GmhCrawler(SitePlugin):
    """G社漫画爬虫 (m.g-mh.org)"""

    # 站点元数据
    SITE_NAME = 'G社漫画'
    SITE_URL = 'https://m.g-mh.org/'

    CATEGORIES = [
        {'id': 'rexue', 'name': '热血', 'url': 'https://m.g-mh.org/manga-tag/rexue'},
        {'id': 'xuanhuan', 'name': '玄幻', 'url': 'https://m.g-mh.org/manga-tag/xuanhuan'},
        {'id': 'lianai', 'name': '恋爱', 'url': 'https://m.g-mh.org/manga-tag/lianai'},
        {'id': 'chuanyue', 'name': '穿越', 'url': 'https://m.g-mh.org/manga-tag/chuanyue'},
        {'id': 'xitong', 'name': '系统', 'url': 'https://m.g-mh.org/manga-tag/xitong'},
        {'id': 'fuchou', 'name': '复仇', 'url': 'https://m.g-mh.org/manga-tag/fuchou'},
        {'id': 'danvzhu', 'name': '大女主', 'url': 'https://m.g-mh.org/manga-tag/danvzhu'},
        {'id': 'kr', 'name': '韩漫', 'url': 'https://m.g-mh.org/manga-genre/kr'},
        {'id': 'cn', 'name': '国漫', 'url': 'https://m.g-mh.org/manga-genre/cn'},
        {'id': 'jp', 'name': '日漫', 'url': 'https://m.g-mh.org/manga-genre/jp'},
    ]
    CATEGORY_CONFIG = {'mode': 'http', 'link_contains': ['/manga/'], 'exclude_contains': ['/manga-genre/', '/manga-tag/', '/chapterlist/']}
    REQUIRES_LOGIN = False
    SUPPORTS_COOKIE_INPUT = False
    # 登录说明：免登录可用；章节图片需要浏览器 JS 解码，无需填写 Cookie
    LOGIN_NOTE = "免登录可用"
    # 全部浏览与下载接口均可通过 HTTP 请求完成，无需浏览器。
    NEEDS_BROWSER = False
    HOME_MODE = 'recommendations'
    HEALTH_PROBE_KEYWORD = '斗破苍穹'

    # 站点配置
    CONFIG = {
        'site_url': 'https://m.g-mh.org/',
        'locators': {
            'search_result': 'xpath:/html/body/main/div/div[5]/div[1]/a',
            'cover_image': 'xpath:/html/body/main/div[2]/div[2]/div[1]/div/div/div/div/div/img',
            'all_chapters_btn': 'xpath:/html/body/main/div[2]/div[2]/div[2]/div/div[5]/button',
            'chapter_list_container': 'xpath:/html/body/main/div[2]/div[2]/div[2]/div/div[7]/div[2]/div[2]/div[1]',
            'chapter_item': 'xpath:/html/body/main/div[2]/div[2]/div[2]/div/div[7]/div[2]/div[2]/div[1]/div',
        },
        'image_attr': 'data-src',
        'chapter_group_size': None,
        # 图片CDN域名与站点不同，带上Referer以防后续启用防盗链
        'image_referer': 'https://m.g-mh.org/',
        'site_id': 'gmh',
        'browse': {
            'home': {'mode': 'http', 'url': 'https://m.g-mh.org/'},
            'search': {'mode': 'http', 'url_template': 'https://m.g-mh.org/s/{keyword}'},
            'detail': {'mode': 'http', 'url_template': '{comic_url}'},
            'images': {'mode': 'http', 'url_template': '{chapter_url}', 'attr': 'data-src|src',
                       'referer': 'https://m.g-mh.org/', 'preview_supported': True},
        },
    }

    def __init__(self, crawler):
        super().__init__(crawler)
        self.crawler = crawler
        self.locators = crawler.locators
        self.image_attr = crawler.image_attr

    @staticmethod
    def _absolute(base_url, value):
        candidate = urljoin(base_url, str(value or '').strip())
        return candidate if candidate.startswith(('http://', 'https://')) else ''

    @staticmethod
    def _ref_for_url(url):
        """Use a path ref when the shared 160-character token limit is exceeded."""
        try:
            return encode_ref(url)
        except ValueError:
            return encode_ref(url.replace('https://m.g-mh.org', '', 1))

    @staticmethod
    def _url_from_ref(ref):
        value = decode_ref(ref)
        return value if value.startswith(('http://', 'https://')) else urljoin('https://m.g-mh.org/', value)

    def _fetch_document(self, url, wait_xpath=None, mode='browser'):
        content = self.ctx.fetch_html(url, mode=mode, wait_xpath=wait_xpath)
        if isinstance(content, bytes):
            content = content.decode('utf-8', errors='replace')
        return html.fromstring(str(content))

    @staticmethod
    def _document(content):
        if isinstance(content, bytes):
            content = content.decode('utf-8', errors='replace')
        return html.fromstring(str(content or '<html></html>'))

    @staticmethod
    def _node_text(node):
        return ' '.join(node.text_content().split()) if node is not None else ''

    def _comic_cards(self, document, base_url):
        cards = []
        seen = set()
        for link in document.xpath('//a[starts-with(@href, "/manga/")]'):
            detail_url = self._absolute(base_url, link.get('href'))
            if not detail_url or detail_url in seen:
                continue
            image = link.xpath('.//img[@alt][1]')
            title = image[0].get('alt', '').strip() if image else ''
            if not title:
                title = self._node_text(link)
            cover_url = ''
            if image:
                cover_url = self._absolute(base_url, image[0].get('src') or image[0].get('data-src'))
            if not title or not cover_url:
                continue
            seen.add(detail_url)
            cards.append((title, detail_url, cover_url, link))
        return cards

    def get_home_feed(self, page=1):
        """Parse the site's recommendation cards without exposing ad links."""
        home_url = self.SITE_URL
        document = self._fetch_document(home_url, mode='http')
        items = []
        for title, detail_url, cover_url, link in self._comic_cards(document, home_url):
            chapter_nodes = link.xpath('.//a[contains(@href, "/chapter/")]|.//a[contains(@href, "/read/")]')
            chapter_url = self._absolute(home_url, chapter_nodes[0].get('href')) if chapter_nodes else ''
            items.append(HomeItem(
                title=title, comic_ref=self._ref_for_url(detail_url), detail_url=detail_url,
                cover=ImageRef(url=cover_url, referer=self.CONFIG['image_referer']), cover_url=cover_url,
                chapter_url=chapter_url, chapter_ref=self._ref_for_url(chapter_url) if chapter_url else '',
                source_urls={'home_url': home_url, 'detail_url': detail_url, 'cover_url': cover_url,
                             'chapter_url': chapter_url},
            ))
        section = HomeSection(id='recommendations', title='推荐漫画', layout='grid', items=items[:20],
                              source_urls={'home_url': home_url})
        return HomeFeed(site_id='gmh', home_url=home_url, status='ok', sections=[section],
                        source_urls={'home_url': home_url})

    def search_comics(self, keyword, page=1):
        """Return every manga card on the mobile search page."""
        search_url = 'https://m.g-mh.org/s/{}'.format(quote_plus(keyword))
        document = self._fetch_document(search_url, mode='http')
        items = []
        for title, detail_url, cover_url, _link in self._comic_cards(document, search_url):
            items.append(ComicSummary(
                site_id='gmh', comic_ref=self._ref_for_url(detail_url), title=title,
                cover=ImageRef(url=cover_url, referer=self.CONFIG['image_referer']), cover_url=cover_url,
                detail_url=detail_url,
                source_urls={'search_url': search_url, 'detail_url': detail_url, 'cover_url': cover_url},
            ))
        return PageResult(site_id='gmh', items=items, page=page, has_more=False,
                          source_url=search_url, source_urls={'search_url': search_url})

    def _detail_chapters(self, document, detail_url):
        nodes = document.xpath('//div[contains(@class, "chapter")]//a[@href]')
        if not nodes:
            nodes = document.xpath('//a[contains(@href, "/chapter/") or contains(@href, "/read/")]')
        entries = []
        seen = set()
        for node in nodes:
            chapter_url = self._absolute(detail_url, node.get('href'))
            if not chapter_url or chapter_url in seen:
                continue
            title_nodes = node.xpath('.//*[contains(@class, "chaptertitle")][1]')
            title = self._best_title(node.get('title'), node.get('aria-label'),
                                     self._node_text(title_nodes[0]) if title_nodes else '', self._node_text(node))
            if not title or title in ('开始阅读', '继续阅读'):
                continue
            seen.add(chapter_url)
            entries.append((chapter_url, title))
        entries.reverse()
        return [ChapterRef(chapter_ref=self._ref_for_url(url), index=index, title=title, url=url,
                           source_urls={'detail_url': detail_url, 'chapter_url': url})
                for index, (url, title) in enumerate(entries, 1)]

    def _chapters_from_api(self, mid, detail_url):
        """Fetch the complete chapter list from the site's public v2 API."""
        try:
            import json
            api_url = 'https://v2.apikk.top/api/v2/manga/get?mid=%s&mode=all' % mid
            content = self.ctx.fetch_html(api_url, mode='http', timeout=20)
            if isinstance(content, bytes):
                content = content.decode('utf-8', errors='replace')
            body = json.loads(content)
            data = body.get('data', {}) if isinstance(body, dict) else {}
            slug_match = re.search(r'/manga/([^/?#]+)', detail_url or '')
            slug = data.get('slug') or (slug_match.group(1) if slug_match else '')
            rows = data.get('chapters') or []
            parsed = []
            for row in rows:
                attrs = row.get('attributes', {}) if isinstance(row, dict) else {}
                chapter_slug = attrs.get('slug', '')
                if not chapter_slug:
                    continue
                parsed.append((attrs.get('order', len(parsed)), chapter_slug,
                               self._best_title(attrs.get('title'), attrs.get('name'), '第%d话' % (len(parsed) + 1))))
            parsed.sort(key=lambda item: item[0])
            result = []
            for order, chapter_slug, title in parsed:
                chapter_url = 'https://m.g-mh.org/manga/%s/%s' % (slug, chapter_slug)
                result.append(ChapterRef(
                    chapter_ref=self._ref_for_url(chapter_url),
                    index=len(result) + 1, title=title, url=chapter_url,
                    source_urls={'detail_url': detail_url, 'chapter_url': chapter_url}))
            return result
        except Exception as exc:
            print('G社漫画章节API失败: %s' % exc)
            return []

    def get_comic_detail(self, comic_ref):
        """Fetch detail metadata and expand the full chapter list."""
        detail_url = self._url_from_ref(comic_ref)
        document = self._fetch_document(detail_url, mode='http')
        title_nodes = document.xpath('//h1[1]|//main//*[self::h2 or self::h3][1]')
        title = self._node_text(title_nodes[0]) if title_nodes else ''
        cover_url = ''
        og_images = document.xpath('//meta[@property="og:image"]/@content')
        if og_images:
            cover_url = self._absolute(detail_url, og_images[0])
        if not cover_url:
            image_nodes = document.xpath('//img[contains(@class, "cover")][1]')
            if image_nodes:
                cover_url = self._absolute(detail_url, image_nodes[0].get('src') or image_nodes[0].get('data-src'))
        description_nodes = document.xpath('//*[contains(@class, "description")][1]|//*[contains(@class, "intro")][1]')
        tags = [self._node_text(node) for node in document.xpath('//*[contains(@class, "tag")]') if self._node_text(node)]
        chapters = []
        mid_nodes = document.xpath('//*[@data-mid]/@data-mid')
        mid = next((str(value) for value in mid_nodes if str(value).isdigit()), '')
        if mid:
            chapters = self._chapters_from_api(mid, detail_url)
        if not chapters:
            chapters = self._detail_chapters(document, detail_url)
        if not chapters:
            try:
                browser_doc = self._fetch_document(detail_url, self.locators.get('chapter_list_container'))
                chapters = self._detail_chapters(browser_doc, detail_url)
            except Exception as exc:
                print('G社漫画详情浏览器回退失败: %s' % exc)
        return ComicDetail(site_id='gmh', comic_ref=comic_ref, title=title, cover_url=cover_url,
                           cover=ImageRef(url=cover_url, referer=self.CONFIG['image_referer']) if cover_url else None,
                           description=self._node_text(description_nodes[0]) if description_nodes else '',
                           tags=tags, detail_url=detail_url, chapters=chapters,
                           source_urls={'detail_url': detail_url, 'cover_url': cover_url,
                                        'chapter_urls': [chapter.url for chapter in chapters]})

    def _browser_chapter_images(self, chapter_url):
        tab = getattr(self.ctx, 'tab', None) or getattr(self.crawler, 'tab', None)
        if tab is None or not hasattr(tab, 'run_js') or not hasattr(tab, 'get'):
            return None
        try:
            tab.get(chapter_url)
        except Exception:
            return []
        js = """
        var nodes = document.querySelectorAll('#chapcontent img[data-path], #chapcontent img[data-src]');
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
                values = []
            if isinstance(values, list) and values:
                cleaned = []
                for value in values:
                    url = self._absolute(chapter_url, str(value or '').strip())
                    if url and is_normal_url(url) and url not in cleaned:
                        cleaned.append(url)
                if cleaned:
                    return cleaned
            time.sleep(0.5)
        return []

    _IMAGE_API = 'https://v2.apikk.top/api/v2/chapter/getinfo'
    _CDN_HOSTS = {2: 'https://c-nd2-1.6wm.top', 'default': 'https://c-nd3-1.6wm.top'}
    _ALT_ALPHABET = '_-9876543210abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ'
    _STD_ALPHABET = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'

    def _fetch_html(self, url):
        fetcher = getattr(self.ctx, 'fetch_html', None)
        if callable(fetcher):
            return fetcher(url, mode='http', timeout=20)
        self.crawler.tab.get(url)
        return self.crawler.tab.html

    @classmethod
    def _decode_images_payload(cls, encoded):
        """Decode the obfuscated chapter image list returned by the public API."""
        if not isinstance(encoded, str) or not encoded.startswith('J7r') or not encoded.endswith('nQ'):
            raise BrowseError('PARSE_EMPTY', 'G社章节图片数据格式无效')
        middle = encoded[3:-2]
        diff = len(middle) - 5
        if diff <= 0:
            raise BrowseError('PARSE_EMPTY', 'G社章节图片数据长度不足')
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
            raise BrowseError('PARSE_EMPTY', 'G社章节图片数据分隔符无效')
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
            raise BrowseError('PARSE_EMPTY', 'G社章节图片数据解码失败') from exc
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
            raise BrowseError('PARSE_EMPTY', 'G社章节页面缺少图片配置')
        ms = str(nodes[0].get('data-ms') or '').strip()
        cs = str(nodes[0].get('data-cs') or '').strip()
        if not ms or not cs:
            raise BrowseError('PARSE_EMPTY', 'G社章节页面缺少图片参数')
        api_url = '%s?m=%s&c=%s' % (self._IMAGE_API, ms, cs)
        try:
            body = json.loads(self._fetch_html(api_url))
        except (TypeError, ValueError) as exc:
            raise BrowseError('PARSE_EMPTY', 'G社章节图片接口返回无效数据') from exc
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
            raise BrowseError('NO_IMAGES', 'G社漫画章节没有可用图片')
        host = self._CDN_HOSTS.get(line, self._CDN_HOSTS['default'])
        return [url if url.startswith(('http://', 'https://')) else host + url for url in paths], api_url

    def get_chapter_images(self, chapter_ref):
        """Extract reader images through the public API and retain hotlink referer."""
        chapter_url = self._url_from_ref(chapter_ref)
        urls, api_url = self._fetch_chapter_image_urls(chapter_url)
        images = [ImageRef(url=url, referer=self.CONFIG['image_referer'], kind='http',
                           source_urls={'chapter_url': chapter_url, 'image_url': url})
                  for url in urls]
        return ChapterImages(site_id='gmh', chapter_ref=chapter_ref, images=images,
                             total=len(images), preview_supported=True,
                             source_urls={'chapter_url': chapter_url, 'api_url': api_url,
                                          'image_urls': [image.url for image in images]})

    def get_cover_image(self, target_comic_tab):
        """封面图片 - 使用src属性（封面用src而非data-src）"""
        try:
            img_ele = target_comic_tab.ele(self.locators['cover_image'], timeout=15)
            cover_url = img_ele.attr('src')
            if not cover_url:
                cover_url = img_ele.attr('data-src')
            print(f"封面图片URL: {cover_url}")
            return cover_url
        except Exception as e:
            print(f"获取封面图片失败: {e}")
            return None

    def search_comic(self, comic_name, comic_id=None):
        search_url = f"https://m.g-mh.org/s/{comic_name}"
        print(f"正在搜索漫画: {comic_name}")
        print(f"搜索URL: {search_url}")

        self.crawler.tab.get(search_url)
        time.sleep(2)

        result_ele = self.crawler.tab.ele(self.locators['search_result'], timeout=10)
        href = result_ele.attr('href')
        print(f"搜索结果链接: {href}")

        target_comic_tab = self.crawler.page.new_tab(href)
        return target_comic_tab

    def get_chapter_count(self, target_comic_tab):
        """获取章节数 - 需要先点击"查看所有章節"展开列表"""
        try:
            # 确保章节列表已展开
            expanded = self._ensure_chapter_list_expanded(target_comic_tab)

            # 获取章节div元素数量
            chapter_divs = target_comic_tab.eles(self.locators['chapter_item'], timeout=10)
            count = len(chapter_divs)

            # 可疑校验：展开失败且数量很少时，等页面继续加载后重读一次，
            # 避免懒加载竞态下把折叠态的部分章节当成全部
            if count <= 20 and not expanded:
                print(f"警告: 检测到 {count} 个章节但展开未确认，等待后重读...")
                time.sleep(3)
                chapter_divs = target_comic_tab.eles(self.locators['chapter_item'], timeout=10)
                count = len(chapter_divs)
                print(f"重读后章节数: {count}")

            print(f"检测到 {count} 个章节")
            return count
        except Exception as e:
            print(f"获取章节数失败: {e}")
        return 0

    def _count_chapters(self, target_comic_tab):
        """统计当前DOM中章节div数量"""
        try:
            return len(target_comic_tab.eles(self.locators['chapter_item'], timeout=10))
        except Exception:
            return 0

    def _ensure_chapter_list_expanded(self, target_comic_tab):
        """确保章节列表已展开（避免重复点击toggle按钮导致关闭）

        展开为懒加载：点击按钮后章节逐步渲染，不能固定sleep(3)后直接数，
        改为轮询等待章节数稳定（连续两次相同）才认为展开完成。
        按钮未就绪/点击失败时重试，避免静默返回导致只数到折叠态的少量章节。
        """
        # 先检查是否已有完整章节列表
        before = self._count_chapters(target_comic_tab)
        if before > 20:
            print(f"章节列表已展开，共{before}章")
            return True

        # 未展开，点击按钮（最多重试3次，每次点击后轮询等待稳定）
        for click_attempt in range(3):
            try:
                btn = target_comic_tab.ele(self.locators['all_chapters_btn'], timeout=5)
                if not btn:
                    print(f"展开按钮未找到（第{click_attempt + 1}次）")
                    time.sleep(1.5)
                    continue
                btn.click()
                print(f"已点击展开按钮（第{click_attempt + 1}次），等待章节列表加载...")
            except Exception as e:
                print(f"点击展开按钮失败（第{click_attempt + 1}次）: {e}")
                time.sleep(1.5)
                continue

            # 轮询等待章节数稳定：最多等15秒，连续两次读数相同即认为加载完成
            prev_count = self._count_chapters(target_comic_tab)
            stable_rounds = 0
            waited = 0.0
            while waited < 15:
                time.sleep(1.0)
                waited += 1.0
                cur_count = self._count_chapters(target_comic_tab)
                if cur_count == prev_count:
                    stable_rounds += 1
                    if stable_rounds >= 2:
                        break
                else:
                    stable_rounds = 0
                prev_count = cur_count

            if cur_count > 20:
                print(f"章节列表展开成功，共{cur_count}章")
                return True
            if cur_count > before:
                # 有增长但没到完整阈值，可能是站内短篇漫画，按实际数量返回
                print(f"章节列表部分展开，共{cur_count}章")
                return True

        print("章节列表展开失败，可能仍为折叠态")
        return False

    def _get_chapter_urls_from_page(self, target_comic_tab):
        """从展开的章节列表获取所有章节URL，按从旧到新排列 - xpath遍历方式"""
        chapter_urls = []

        try:
            # 确保章节列表已展开
            self._ensure_chapter_list_expanded(target_comic_tab)

            # 1. 先获取所有章节div元素，确定数量
            chapter_divs = target_comic_tab.eles(self.locators['chapter_item'], timeout=20)
            total_chapters = len(chapter_divs)
            print(f"找到 {total_chapters} 个章节div")

            if total_chapters > 0:
                # 2. 遍历每个div，获取其中的a标签
                for i in range(1, total_chapters + 1):
                    try:
                        a_ele = target_comic_tab.ele(
                            f'xpath:/html/body/main/div[2]/div[2]/div[2]/div/div[7]/div[2]/div[2]/div[1]/div[{i}]/a',
                            timeout=5
                        )
                        href = a_ele.attr('href')
                        # 章节标题在 .chaptertitle span 内（a元素文本会混入日期"9月15日"），
                        # 优先取 span 文本；旧章节只有序号（如"01"），新章节有真实标题（如"第521回 完结篇"）
                        title = ''
                        try:
                            t_ele = a_ele.ele('xpath:.//span[contains(@class, "chaptertitle")]', timeout=1)
                            if t_ele and t_ele.text:
                                title = t_ele.text.strip()
                        except Exception:
                            pass
                        if not title:
                            title = a_ele.text.strip() if a_ele.text else f"第{i}章"
                        if href:
                            chapter_urls.append({
                                'num': i,
                                'url': href if href.startswith('http') else f"https://m.g-mh.org{href}",
                                'title': title
                            })
                    except Exception as e:
                        print(f"提取第{i}个章节链接失败: {e}")

                # 从新到旧排列，反转为从旧到新
                chapter_urls = list(reversed(chapter_urls))
                for i, item in enumerate(chapter_urls, 1):
                    item['num'] = i

        except Exception as e:
            print(f"从页面获取章节URL失败: {e}")

        print(f"共获取 {len(chapter_urls)} 个章节URL")
        return chapter_urls

    def get_chapter_image_urls(self, chapter_tab):
        """从章节页面提取所有图片URL - xpath遍历方式"""
        herf_list = []

        try:
            time.sleep(2)

            # 1. 先获取图片容器元素，确定数量
            img_containers = chapter_tab.eles(
                'xpath:/html/body/main/section/div/div/div[5]/div[2]/div[1]/div[1]/div',
                timeout=10
            )
            total_imgs = len(img_containers)
            print(f"找到 {total_imgs} 个图片容器")

            if total_imgs > 0:
                # 2. 遍历每个容器，获取其中的img
                for i in range(1, total_imgs + 1):
                    try:
                        img_ele = chapter_tab.ele(
                            f'xpath:/html/body/main/section/div/div/div[5]/div[2]/div[1]/div[1]/div[{i}]/img',
                            timeout=5
                        )
                        src = img_ele.attr('data-src')
                        if not src:
                            src = img_ele.attr('src')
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
                    img_containers = chapter_tab.eles(
                        'xpath:/html/body/main/section/div/div/div[5]/div[2]/div[1]/div[1]/div',
                        timeout=5
                    )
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

    def collect_chapters_images(self, target_comic_tab, chapter_start=1, chapter_end=0, max_threads=3,
                                progress_callback=None):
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
