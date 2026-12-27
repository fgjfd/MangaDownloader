# 登录要求：无需登录
# Cookie 支持：不需要 Cookie
# 登录说明：免登录即可浏览、搜索；章节页通过站点阅读器读取，无需登录
import re
import time
import threading
from urllib.parse import quote, urljoin, urlparse

from lxml import html

from server.models import (ChapterImages, ChapterRef, ComicDetail, ComicSummary,
                           HomeFeed, HomeItem, HomeSection, ImageRef, PageResult)
from server.plugin_base import BrowseError, SitePlugin
from server.plugin_support.http import fetch_html_text
from server.plugin_support.images import is_placeholder_image
from server.refs import decode_ref, encode_ref
from utils import is_normal_url

# 站点登录标注：REQUIRES_LOGIN=False；SUPPORTS_COOKIE_INPUT=False；免登录可用；公开章节可直接浏览与下载，无需填写 Cookie

class WmhCrawler(SitePlugin):
    """漫画1234爬虫 (m.wmh1234.com)"""

    # 站点元数据
    SITE_NAME = '漫画1234'
    SITE_URL = 'http://m.wmh1234.com/'

    CATEGORIES = [
        {'id': 'rexue', 'name': '热血', 'url': 'http://m.wmh1234.com/category/tags/6'},
        {'id': 'xuanhuan', 'name': '玄幻', 'url': 'http://m.wmh1234.com/category/tags/10'},
        {'id': 'lianai', 'name': '恋爱', 'url': 'http://m.wmh1234.com/category/tags/17'},
        {'id': 'gaoxiao', 'name': '搞笑', 'url': 'http://m.wmh1234.com/category/tags/13'},
        {'id': 'dushi', 'name': '都市', 'url': 'http://m.wmh1234.com/category/tags/31'},
        {'id': 'kehuan', 'name': '科幻', 'url': 'http://m.wmh1234.com/category/tags/8'},
        {'id': 'qihuan', 'name': '奇幻', 'url': 'http://m.wmh1234.com/category/tags/96'},
        {'id': 'maoxian', 'name': '冒险', 'url': 'http://m.wmh1234.com/category/tags/7'},
        {'id': 'xiaoyuan', 'name': '校园', 'url': 'http://m.wmh1234.com/category/tags/11'},
        {'id': 'gufeng', 'name': '古风', 'url': 'http://m.wmh1234.com/category/tags/28'},
        {'id': 'juqing', 'name': '剧情', 'url': 'http://m.wmh1234.com/category/tags/84'},
        {'id': 'xuanyi', 'name': '悬疑', 'url': 'http://m.wmh1234.com/category/tags/18'},
        {'id': 'chuanyue', 'name': '穿越', 'url': 'http://m.wmh1234.com/category/tags/14'},
        {'id': 'kongbu', 'name': '恐怖', 'url': 'http://m.wmh1234.com/category/tags/19'},
        {'id': 'wuxia', 'name': '武侠', 'url': 'http://m.wmh1234.com/category/tags/66'},
        {'id': 'lingyi', 'name': '灵异', 'url': 'http://m.wmh1234.com/category/tags/26'},
        {'id': 'danvzhu', 'name': '大女主', 'url': 'http://m.wmh1234.com/category/tags/172'},
        {'id': 'baihe', 'name': '百合', 'url': 'http://m.wmh1234.com/category/tags/27'},
        {'id': 'tuili', 'name': '推理', 'url': 'http://m.wmh1234.com/category/tags/112'},
        {'id': 'zhandou', 'name': '战斗', 'url': 'http://m.wmh1234.com/category/tags/107'},
        {'id': 'zhiyu', 'name': '治愈', 'url': 'http://m.wmh1234.com/category/tags/67'},
        {'id': 'jingji', 'name': '竞技', 'url': 'http://m.wmh1234.com/category/tags/23'},
        {'id': 'chongsheng', 'name': '重生', 'url': 'http://m.wmh1234.com/category/tags/171'},
        {'id': 'xitong', 'name': '系统', 'url': 'http://m.wmh1234.com/category/tags/173'},
        {'id': 'zongcai', 'name': '总裁', 'url': 'http://m.wmh1234.com/category/tags/170'},
        {'id': 'bazong', 'name': '霸总', 'url': 'http://m.wmh1234.com/category/tags/9'},
        {'id': 'yineng', 'name': '异能', 'url': 'http://m.wmh1234.com/category/tags/108'},
        {'id': 'xiuxian', 'name': '修仙', 'url': 'http://m.wmh1234.com/category/tags/178'},
        {'id': 'more', 'name': '末日', 'url': 'http://m.wmh1234.com/category/tags/175'},
        {'id': 'danmei', 'name': '耽美', 'url': 'http://m.wmh1234.com/category/tags/16'},
        {'id': 'riman', 'name': '日漫', 'url': 'http://m.wmh1234.com/category/tags/240'},
        {'id': 'guoman', 'name': '国漫', 'url': 'http://m.wmh1234.com/category/tags/257'},
        {'id': 'hanman', 'name': '韩漫', 'url': 'http://m.wmh1234.com/category/tags/209'},
    ]
    CATEGORY_CONFIG = {'mode': 'http', 'link_contains': ['/comic/'], 'link_regex': r'/comic/\d+\.html', 'wait_xpath': 'a[href*="/comic/"]', 'scroll_times': 1}
    REQUIRES_LOGIN = False
    SUPPORTS_COOKIE_INPUT = False
    # 登录说明：免登录可用；公开章节可直接浏览与下载，无需填写 Cookie
    LOGIN_NOTE = "免登录可用；公开章节可直接浏览与下载，无需填写 Cookie"
    NEEDS_BROWSER = False
    HEALTH_PROBE_KEYWORD = '斗破'
    HOME_MODE = 'recommendations'
    PLAN_CONCURRENCY = 4

    # 站点配置
    CONFIG = {
        'site_url': 'http://m.wmh1234.com/',
        'locators': {
            'search_result': 'xpath:/html/body/main[1]/section[2]/div[2]/article[1]/a[1]',
            'cover_image': 'xpath:/html/body/main[1]/section[1]/div[2]/div[1]/div[1]/img[1]',
            'chapter_list_container': 'xpath:/html/body/main[1]/section[4]/div[1]/div[2]/div[1]',
            'chapter_item': 'xpath:/html/body/main[1]/section[4]/div[1]/div[2]/div[1]/a',
        },
        'image_attr': 'data-src',
        'chapter_group_size': None,
    }

    def __init__(self, crawler):
        super().__init__(crawler)

    @staticmethod
    def _text(value):
        return ' '.join(str(value or '').split()).strip()

    @staticmethod
    def _valid_image(url):
        lowered = url.lower()
        blocked = ('placeholder', 'blank.gif', 'spacer', 'logo', 'avatar', 'ad.')
        return bool(url and is_normal_url(url) and not any(item in lowered for item in blocked)
                    and not is_placeholder_image(url, extra_blocked=('placeholder',)))

    def _fetch_document(self, url, timeout=12, attempts=2):
        """Fetch server-rendered HTML over plain HTTP with bounded retries.

        The current mobile site rejects/slow-walks browser navigations and
        returns full SSR HTML to HTTP clients, so browser fallback only adds
        latency and can blow the health probe budget.
        """
        target_url = url.replace('https://m.wmh1234.com', 'http://m.wmh1234.com', 1)
        is_search = '/search' in urlparse(target_url).path
        is_chapter_path = (bool(re.search(r'/comic/\d+/\d+\.html|/go/', target_url)) or
                           'reader.' in urlparse(target_url).hostname.lower())
        last_error = None
        first_attempts = max(attempts, 2) if (is_chapter_path or is_search) else 1
        for attempt in range(first_attempts):
            try:
                content = fetch_html_text(self.ctx, target_url, mode='http',
                                          wait_xpath=None, scroll_times=0, timeout=min(timeout, 8))
                if content:
                    return html.fromstring(str(content)), target_url
            except Exception as exc:  # noqa: BROAD_EXCEPT_OK - adapters raise varied errors
                last_error = exc
                print('漫画1234 http抓取失败(第{}次): {}'.format(attempt + 1, exc))
        # Fallback to the desktop origin for non-chapter/non-search pages when mobile is slow-walked.
        if not is_chapter_path and not is_search and 'm.wmh1234.com' in target_url:
            fallback = target_url.replace('http://m.wmh1234.com', 'https://www.wmh1234.com', 1)
            try:
                content = fetch_html_text(self.ctx, fallback, mode='http',
                                          wait_xpath=None, scroll_times=0, timeout=min(timeout, 12))
                if content:
                    return html.fromstring(str(content)), fallback
            except Exception as exc:  # noqa: BROAD_EXCEPT_OK
                last_error = exc
                print('漫画1234 www 回退抓取失败: {}'.format(exc))
        if last_error is not None:
            return None, target_url
        return None, target_url

    @staticmethod
    def _absolute(base, value):
        try:
            value = str(value or '').strip()
            if not value:
                return ''
            candidate = urljoin(base, value)
            return candidate if candidate.startswith(('http://', 'https://')) else ''
        except (TypeError, ValueError):
            return ''

    def _card(self, node, base):
        href = self._absolute(base, node.get('href', ''))
        path = href.split('?', 1)[0].split('#', 1)[0].lower()
        if not href:
            return None
        new_detail = re.search(r'/comic/\d+\.html$', path)
        legacy_detail = ('/manhua/' in path and
                         not any('/manhua/' + part in path for part in ('theme', 'area', 'tag', 'category')))
        if not (new_detail or legacy_detail):
            return None
        image_nodes = node.xpath('.//img')
        cover = ''
        title = ''
        for image in image_nodes:
            if not title:
                alt = self._text(image.get('alt', ''))
                if alt and alt.lower() not in ('logo', '广告'):
                    title = alt
            if not cover:
                for attr in ('data-src', 'data-original', 'data-lazy-src', 'src'):
                    candidate = self._absolute(base, image.get(attr, ''))
                    if self._valid_image(candidate):
                        cover = candidate
                        break
        if not title:
            title = self._text(node.get('title', ''))
        if not title:
            title = self._text(node.text_content())
        if new_detail and title:
            title = re.sub(r'^(?:▶\s*)+', '', title)
            title = re.split(r'\s+(?:连载中|已完结|完结|第\d+话)', title)[0].strip()
        if not title or title in ('广告', '广告位', '开始阅读', '继续阅读'):
            return None
        return ComicSummary(site_id=self._site_id(), comic_ref=encode_ref(href), title=title,
                            cover=ImageRef(url=cover, referer=self.SITE_URL) if cover else None,
                            cover_url=cover, detail_url=href,
                            source_urls={'detail_url': href, 'cover_url': cover})

    def _parse_cards(self, document, base):
        cards = []
        seen = set()
        anchors = document.xpath('//a[contains(@href, "/manhua/") or contains(@href, "/comic/")]')
        for node in anchors:
            card = self._card(node, base)
            if card is not None and card.detail_url not in seen:
                seen.add(card.detail_url)
                cards.append(card)
        return cards

    def get_home_feed(self, page=1):
        """Return real homepage cards or the explicit search-only fallback."""
        document, home_url = self._fetch_document(self.SITE_URL)
        if document is None:
            return HomeFeed(site_id=self._site_id(), home_url=home_url,
                            status='search_only', sections=[],
                            notice='首页暂时无法访问，可直接搜索漫画',
                            source_urls={'home_url': home_url})
        cards = self._parse_cards(document, home_url)
        if not cards:
            return HomeFeed(site_id=self._site_id(), home_url=home_url,
                            status='search_only', sections=[],
                            notice='首页未解析到可用漫画，可直接搜索漫画',
                            source_urls={'home_url': home_url})
        section = HomeSection(id='home', title='首页推荐', layout='grid',
                              items=[HomeItem(title=item.title, comic_ref=item.comic_ref,
                                              detail_url=item.detail_url, cover=item.cover,
                                              cover_url=item.cover_url,
                                              source_urls={'home_url': home_url,
                                                           'section_url': home_url,
                                                           'detail_url': item.detail_url,
                                                           'cover_url': item.cover_url})
                                     for item in cards],
                              section_url=home_url,
                              source_urls={'home_url': home_url, 'section_url': home_url})
        return HomeFeed(site_id=self._site_id(), home_url=home_url, status='ok',
                        sections=[section], source_urls={'home_url': home_url})

    def search_comics(self, keyword, page=1):
        """Search all parseable comic cards without fabricating a result."""
        search_url = 'http://m.wmh1234.com/search?key={}'.format(quote(keyword))
        document, final_url = self._fetch_document(search_url)
        if document is None:
            raise BrowseError('TIMEOUT', '漫画1234搜索页面无法访问')
        cards = self._parse_cards(document, final_url)
        return PageResult(site_id=self._site_id(), items=cards, page=page,
                          source_url=final_url, source_urls={'search_url': final_url})

    def _resolve_ref(self, comic_ref):
        if comic_ref.startswith(('http://', 'https://')):
            return comic_ref
        raw_ref = comic_ref
        try:
            decoded = decode_ref(comic_ref)
            if decoded.startswith(('http://', 'https://')):
                return decoded
            raw_ref = decoded
        except ValueError:
            pass
        raw_ref = raw_ref.strip('/')
        if raw_ref.startswith(('comic/', 'manhua/')):
            return urljoin(self.SITE_URL, '/' + raw_ref)
        return urljoin(self.SITE_URL, '/manhua/' + raw_ref)

    def _parse_chapters(self, document, detail_url):
        entries = []
        seen = set()
        new_style = re.search(r'/comic/\d+\.html$', detail_url.split('?', 1)[0])
        for node in document.xpath('//a[@href]'):
            href = self._absolute(detail_url, node.get('href', ''))
            if not href or href in seen:
                continue
            path = href.split('?', 1)[0]
            is_old = '/go/' in path
            is_new = bool(new_style and re.search(r'/comic/\d+/\d+\.html$', path))
            if not (is_old or is_new):
                continue
            title = self._best_title(node.get('title'), node.get('aria-label'),
                                     self._text(node.text_content()), '第{}章'.format(len(entries) + 1))
            if title in ('开始阅读', '继续阅读', '从头开始阅读'):
                continue
            seen.add(href)
            entries.append((href, title))
        if new_style:
            entries.reverse()
        return [ChapterRef(chapter_ref=encode_ref(href), index=index, title=title, url=href,
                           source_urls={'detail_url': detail_url, 'chapter_url': href})
                for index, (href, title) in enumerate(entries, 1)]

    def get_comic_detail(self, comic_ref):
        """Resolve a detail reference and parse metadata plus ordered chapters."""
        detail_url = self._resolve_ref(comic_ref)
        document, final_url = self._fetch_document(detail_url)
        if document is None:
            raise BrowseError('TIMEOUT', '漫画1234详情页面无法访问')
        heading = self._text(document.xpath('string((//h1|//h2)[1])'))
        page_title = self._text(document.xpath('string(//title[1])'))
        if not heading or heading in ('作品详情', '漫画详情'):
            heading = re.sub(r'\s*[-_|]\s*漫画1234网.*$', '', page_title).strip()
        title = heading or page_title
        image_nodes = document.xpath('//main//img | //img[contains(@class, "cover")] | //img')
        cover = ''
        for image in image_nodes:
            for attr in ('src', 'data-src', 'data-original', 'data-lazy-src'):
                candidate = self._absolute(final_url, image.get(attr, ''))
                if self._valid_image(candidate):
                    cover = candidate
                    break
            if cover:
                break
        author = self._text(document.xpath('string((//*[contains(@class, "author")])[1])'))
        description = self._text(document.xpath('string((//*[contains(@class, "description") or contains(@class, "intro")])[1])'))
        chapters = self._parse_chapters(document, final_url)
        return ComicDetail(site_id=self._site_id(), comic_ref=encode_ref(final_url),
                           title=title, cover=ImageRef(url=cover, referer=self.SITE_URL) if cover else None,
                           cover_url=cover, detail_url=final_url, author=author,
                           description=description, chapters=chapters,
                           source_urls={'detail_url': final_url, 'cover_url': cover})

    def get_chapter_images(self, chapter_ref):
        """Return HTTP image references from a server-rendered chapter page."""
        try:
            chapter_url = decode_ref(chapter_ref)
        except ValueError as exc:
            raise BrowseError('INVALID_REF', '章节引用无效') from exc
        chapter_url = chapter_url.replace('https://www.wmh1234.com', 'http://m.wmh1234.com', 1)
        chapter_url = chapter_url.replace('https://m.wmh1234.com', 'http://m.wmh1234.com', 1)
        document, final_url = self._fetch_document(chapter_url, timeout=10, attempts=2)
        if document is None:
            raise BrowseError('TIMEOUT', '漫画1234章节页面无法访问')
        # Chapter links redirect through a tiny JS page (/go/...) to the reader.
        hops = 0
        while hops < 3:
            html_text = html.tostring(document, encoding='unicode')
            match = re.search(r'location\.replace\(\s*["\']([^"\']+)["\']', html_text)
            if not match:
                break
            target = self._absolute(final_url, match.group(1))
            if not target:
                break
            hops += 1
            reader_timeout, reader_attempts = (10, 3) if 'reader.' in target else (10, 2)
            document, final_url = self._fetch_document(target, timeout=reader_timeout,
                                                       attempts=reader_attempts)
            if document is None:
                raise BrowseError('TIMEOUT', '漫画1234阅读页无法访问')
        urls = []
        seen = set()
        chapter_nodes = document.xpath('//img[@data-src] | //main//img | //img')
        for image in chapter_nodes:
            raw = (image.get('data-src') or image.get('data-original') or
                   image.get('data-lazy-src') or image.get('src') or '').strip()
            candidate = self._absolute(final_url, raw)
            lowered = candidate.lower()
            if ('/images/cover/' in lowered or 'placeholder' in lowered or
                    '/template/' in lowered or not self._valid_image(candidate)):
                continue
            if candidate not in seen:
                seen.add(candidate)
                urls.append(candidate)
        if not urls:
            raise BrowseError('NO_IMAGES', '章节页面未解析到可用图片')
        images = [ImageRef(url=url, referer=self.SITE_URL, kind='http',
                           source_urls={'chapter_url': final_url, 'image_url': url})
                  for url in urls]
        return ChapterImages(site_id=self._site_id(), chapter_ref=chapter_ref,
                             images=images, total=len(images), preview_supported=True,
                             source_urls={'chapter_url': final_url})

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
        search_url = f"http://m.wmh1234.com/search?key={quote(comic_name)}"
        print(f"正在搜索漫画: {comic_name}")
        print(f"搜索URL: {search_url}")

        # 重试机制 - 处理偶发加载失败或SmartScreen拦截
        max_retries = 3
        href = None
        for attempt in range(1, max_retries + 1):
            self.crawler.tab.get(search_url)
            time.sleep(3)
            # 处理Edge SmartScreen警告
            self._handle_smartscreen(self.crawler.tab)
            try:
                result_ele = self.crawler.tab.ele(self.locators['search_result'], timeout=15)
                href = result_ele.attr('href')
                if href:
                    break
            except Exception as e:
                print(f"第{attempt}次搜索未找到结果: {e}")
                if attempt < max_retries:
                    time.sleep(2)

        if not href:
            raise Exception(f"搜索'{comic_name}'失败，已重试{max_retries}次")
        print(f"搜索结果链接: {href}")

        target_comic_tab = self.crawler.page.new_tab(href)
        time.sleep(3)
        # 处理Edge SmartScreen警告
        self._handle_smartscreen(target_comic_tab)
        return target_comic_tab

    def get_chapter_count(self, target_comic_tab):
        """获取章节数 - 章节列表已完整加载，无需展开"""
        try:
            all_a = target_comic_tab.eles(self.locators['chapter_item'], timeout=20)
            total = len(all_a)
            # a[1]是"APP观看"推广链接，非章节，需排除
            count = total - 1 if total > 0 else 0
            print(f"检测到 {count} 个章节（排除1个APP推广链接）")
            return count
        except Exception as e:
            print(f"获取章节数失败: {e}")
            return 0

    def _get_chapter_urls_from_page(self, target_comic_tab):
        """从章节列表获取所有章节URL，按从旧到新排列 - xpath遍历方式

        注意：a[1]是"APP观看"推广链接，需从a[2]开始遍历
        章节顺序已是从旧到新，无需reversed()
        """
        chapter_urls = []

        try:
            # 1. 先获取所有a元素，确定数量
            all_a = target_comic_tab.eles(self.locators['chapter_item'], timeout=20)
            total = len(all_a)
            print(f"找到 {total} 个a元素")

            if total > 1:
                # 2. 从a[2]开始遍历（跳过a[1]的APP推广链接）
                for i in range(2, total + 1):
                    try:
                        a_ele = target_comic_tab.ele(
                            f'xpath:/html/body/main[1]/section[4]/div[1]/div[2]/div[1]/a[{i}]',
                            timeout=5
                        )
                        href = a_ele.attr('href')
                        title = a_ele.text.strip() if a_ele.text else f"第{len(chapter_urls) + 1}章"
                        if href and '/go/' in href:
                            chapter_urls.append({
                                'num': len(chapter_urls) + 1,
                                'url': href,
                                'title': title
                            })
                    except Exception as e:
                        print(f"提取第{i}个a元素失败: {e}")

        except Exception as e:
            print(f"从页面获取章节URL失败: {e}")

        print(f"共获取 {len(chapter_urls)} 个章节URL")
        return chapter_urls

    def get_chapter_image_urls(self, chapter_tab):
        """从章节页面提取所有图片URL - xpath遍历方式

        图片在 /html/body/main[1]/img[N]，URL在data-src属性
        data-src已在SSR HTML中，无需滚动触发懒加载
        """
        herf_list = []

        try:
            time.sleep(2)

            # 1. 先获取图片元素，确定数量
            img_containers = chapter_tab.eles('xpath:/html/body/main[1]/img', timeout=10)
            total_imgs = len(img_containers)
            print(f"找到 {total_imgs} 个图片元素")

            if total_imgs > 0:
                # 2. 遍历每个img，获取data-src
                for i in range(1, total_imgs + 1):
                    try:
                        img_ele = chapter_tab.ele(
                            f'xpath:/html/body/main[1]/img[{i}]',
                            timeout=5
                        )
                        src = img_ele.attr('data-src')
                        if not src:
                            src = img_ele.attr('src')
                        if src and is_normal_url(src) and 'placeholder' not in src:
                            herf_list.append(src)
                        else:
                            print(f"第{i}张图片URL无效: {src}")
                    except Exception as e:
                        print(f"提取第{i}张图片时出错: {e}")

            print(f"共提取 {len(herf_list)} 张图片")

        except Exception as e:
            print(f"提取图片URL失败: {e}")

        return herf_list

    def _handle_smartscreen(self, tab):
        """处理Edge SmartScreen安全警告 - 自动点击'不阻止此站点'"""
        try:
            btn = tab.ele('text:不阻止', timeout=3)
            if btn:
                print("检测到Edge SmartScreen警告，点击'不阻止此站点'")
                btn.click()
                time.sleep(3)
                return True
        except:
            pass
        return False

    def collect_chapter_images(self, chapter_info, max_wait_time=5):
        chapter_num = chapter_info['chapter_num']
        chapter_url = chapter_info['url']
        main_tab = chapter_info['main_tab']

        print(f"正在处理章节{chapter_num}: {chapter_url}")

        try:
            chapter_tab = main_tab.new_tab(chapter_url)
            time.sleep(3)

            # 处理Edge SmartScreen警告
            self._handle_smartscreen(chapter_tab)

            # 等待章节内容加载 - 重试机制
            # /go/链接会重定向到 reader.hqread.cc 阅读页
            retry_count = 0
            max_retries = 3

            while retry_count <= max_retries:
                try:
                    img_containers = chapter_tab.eles('xpath:/html/body/main[1]/img', timeout=5)
                    if len(img_containers) > 0:
                        print(f"章节{chapter_num}检测到{len(img_containers)}张图片")
                        break
                except:
                    pass

                if retry_count < max_retries:
                    retry_count += 1
                    print(f"章节{chapter_num} 未检测到图片，第{retry_count}次重新加载...")
                    chapter_tab.get(chapter_url)
                    time.sleep(3)
                    self._handle_smartscreen(chapter_tab)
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
