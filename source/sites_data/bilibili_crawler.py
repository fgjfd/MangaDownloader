# 登录要求：需要登录（完整/付费功能）
# Cookie 支持：支持，用户可在诊断页填写 Cookie
# 登录说明：免费内容可浏览/搜索；付费或受限章节需登录并填写 Cookie；章节图使用浏览器解密
import re
import time
from html.parser import HTMLParser
from urllib.parse import quote
from urllib.parse import urljoin

from server.models import ChapterImages
from server.models import ChapterRef
from server.models import ComicDetail
from server.models import ComicSummary
from server.models import HomeFeed
from server.models import HomeItem
from server.models import HomeSection
from server.models import ImageRef
from server.models import PageResult
from server.plugin_base import BrowseError
from server.plugin_base import SitePlugin
from server.refs import decode_ref
from server.refs import encode_ref
from utils import is_normal_url

# 解析失败类异常：页面结构变化、网络抖动、浏览器页面断开等，统一按"没解析到内容"处理
_PARSE_FAILURES = (AttributeError, OSError, RuntimeError, TypeError, ValueError)
_BROWSER_ERROR_TYPES = None


def _browser_error_types():
    """DrissionPage 的异常基类（惰性导入，避免纯 HTTP 场景在启动时加载浏览器依赖）。"""
    global _BROWSER_ERROR_TYPES
    if _BROWSER_ERROR_TYPES is None:
        try:
            from DrissionPage.errors import BaseError
        except ImportError:  # pragma: no cover - 缺少浏览器依赖时只能用内置异常
            _BROWSER_ERROR_TYPES = ()
        else:
            _BROWSER_ERROR_TYPES = (BaseError,)
    return _BROWSER_ERROR_TYPES


def _browse_failures():
    return _PARSE_FAILURES + _browser_error_types()


class _CardParser(HTMLParser):
    def __init__(self):
        HTMLParser.__init__(self)
        self.cards = []
        self._anchor = None
        self._images = []
        self._text = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        href = attributes.get("href", "")
        if tag == "a" and "/detail/mc" in href:
            self._anchor = {"href": href, "title": attributes.get("title", ""),
                            "text": [], "images": []}
            self._images = []
            self._text = []
        elif self._anchor is not None and tag == "img":
            # 同一个卡片里可能同时有封面图和排名/角标小图，全部收集后统一挑选
            self._images.append(attributes)

    def handle_data(self, data):
        if self._anchor is not None:
            self._anchor["text"].append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._anchor is not None:
            self._anchor["text"] = " ".join(self._anchor["text"]).strip()
            self._anchor["images"] = self._images
            self._anchor["image"] = {}
            self.cards.append(self._anchor)
            self._anchor = None
            self._images = []

# 站点登录标注：REQUIRES_LOGIN=True；SUPPORTS_COOKIE_INPUT=True；完整功能需登录；免费内容可浏览/搜索，付费章节与下载可能需要登录并填写 Cookie

class BilibiliCrawler(SitePlugin):
    """哔哩哔哩漫画爬虫 (manga.bilibili.com)

    该站点图片经ECDH密钥交换加密，浏览器解密后以blob+canvas渲染（无img元素），
    采用 createObjectURL钩子 + 翻页遍历 的方式捕获解密后的明文图片。
    章节数据从详情页Vue组件实例(episodeData)中提取。
    """

    # 站点元数据
    SITE_NAME = '哔哩哔哩漫画'
    SITE_URL = 'https://manga.bilibili.com/'

    CATEGORIES = [
        {'id': 'rexue', 'name': '热血', 'url': 'https://manga.bilibili.com/classify?styles=999'},
        {'id': 'xuanhuan', 'name': '玄幻', 'url': 'https://manga.bilibili.com/classify?styles=1016'},
        {'id': 'gaoxiao', 'name': '搞笑', 'url': 'https://manga.bilibili.com/classify?styles=994'},
        {'id': 'lianai', 'name': '恋爱', 'url': 'https://manga.bilibili.com/classify?styles=995'},
        {'id': 'shaonv', 'name': '少女', 'url': 'https://manga.bilibili.com/classify?styles=1026'},
        {'id': 'maoxian', 'name': '冒险', 'url': 'https://manga.bilibili.com/classify?styles=1013'},
        {'id': 'gufeng', 'name': '古风', 'url': 'https://manga.bilibili.com/classify?styles=997'},
        {'id': 'qihuan', 'name': '奇幻', 'url': 'https://manga.bilibili.com/classify?styles=998'},
        {'id': 'xuanyi', 'name': '悬疑', 'url': 'https://manga.bilibili.com/classify?styles=1023'},
        {'id': 'dushi', 'name': '都市', 'url': 'https://manga.bilibili.com/classify?styles=1002'},
        {'id': 'wuxia', 'name': '武侠仙侠', 'url': 'https://manga.bilibili.com/classify?styles=1092'},
        {'id': 'jingji', 'name': '游戏竞技', 'url': 'https://manga.bilibili.com/classify?styles=1088'},
        {'id': 'qingchun', 'name': '青春', 'url': 'https://manga.bilibili.com/classify?styles=1060'},
        {'id': 'xihuan', 'name': '西幻', 'url': 'https://manga.bilibili.com/classify?styles=1054'},
    ]
    CATEGORY_CONFIG = {'mode': 'browser', 'link_contains': ['/detail/mc'], 'require_cover': False, 'wait_xpath': 'a[href*="/detail/mc"]', 'scroll_times': 3, 'timeout': 35}
    # 实测B漫必须登录（Cookie）才能正常浏览/阅读，否则章节列表与阅读页均不可用
    REQUIRES_LOGIN = True
    SUPPORTS_COOKIE_INPUT = True
    # 登录说明：完整功能需登录；免费内容可浏览/搜索，付费章节与下载可能需要登录并填写 Cookie
    LOGIN_NOTE = "完整功能需登录；免费内容可浏览/搜索，付费章节与下载可能需要登录并填写 Cookie"
    # 支持Cookie输入（登录态解锁已购章节）
    # 章节数直接取自详情页Vue完整章节数据，天然稳定，跳过download_flow的重复校验
    STABLE_CHAPTER_COUNT = True

    # 页面加载前注入的钩子：捕获所有createObjectURL产生的blob（解密后的明文图片）
    # 同时记录每张画布最后绘制的blob地址：预加载/并行解密会让捕获顺序与阅读顺序不一致，
    # 翻页时按画布实际位置读取__lastBlobUrl 才能还原真实阅读顺序。
    BLOB_HOOK_JS = """
    window.__captured_blobs = window.__captured_blobs || [];
    if (!window.__blob_hook_installed) {
        window.__blob_hook_installed = true;
        var __orig_cob = URL.createObjectURL.bind(URL);
        URL.createObjectURL = function(obj) {
            var url = __orig_cob(obj);
            if (url.indexOf('blob:') === 0) {
                var cv = document.querySelector('canvas');
                var pos = null;
                if (cv) {
                    var r = cv.getBoundingClientRect();
                    pos = {x: r.x, y: r.y};
                }
                window.__captured_blobs.push({url: url, size: obj.size || 0, type: obj.type || '', at: Date.now(), canvas: pos});
            }
            return url;
        };
        var __orig_drawImage = CanvasRenderingContext2D.prototype.drawImage;
        CanvasRenderingContext2D.prototype.drawImage = function() {
            try {
                var src = arguments[0];
                var srcUrl = src && (src.src || src.currentSrc || src.__lastBlobUrl);
                if (srcUrl && String(srcUrl).indexOf('blob:') === 0) {
                    this.canvas.__lastBlobUrl = srcUrl;
                }
            } catch (e) {}
            return __orig_drawImage.apply(this, arguments);
        };
    }
    """

    # 读取阅读器当前页码: 返回 [当前页, 总页数]
    PAGE_INFO_JS = """
    var texts = [];
    var spans = document.querySelectorAll('span, div');
    for (var i = 0; i < spans.length; i++) {
        var t = (spans[i].innerText || '').trim();
        var m = t.match(/^(\\d+)\\s*\\/\\s*(\\d+)$/);
        if (m) texts.push([parseInt(m[1]), parseInt(m[2])]);
    }
    return texts.length ? texts[0] : [0, 0];
    """

    # 翻页JS：B漫阅读器有两种布局，需按容器可滚性分流——
    # 1) 长条滚动阅读器（隐山梦谈等）：全部页面canvas竖排于.ps-container，
    #    scrollHeight>>clientHeight，滚动容器即翻页；
    # 2) 跨页canvas阅读器（鬼灭之刃等）：无滚动容器，仅当前跨页canvas存在，
    #    实测点击画布右90%区域为唯一稳定翻页方式（scroll/keyboard/箭头合成事件均被过滤）。
    NEXT_PAGE_JS = """
    var c = document.querySelector('.ps-container');
    if (c && c.scrollHeight > c.clientHeight + 50) {
        c.scrollTop += Math.max(600, c.clientHeight);
        return;
    }
    var cv = document.querySelector('canvas');
    if (cv) {
        var r = cv.getBoundingClientRect();
        var x = r.x + r.width * 0.9, y = r.y + r.height * 0.5;
        ['pointerdown','mousedown','pointerup','mouseup','click'].forEach(function(t){
            cv.dispatchEvent(new MouseEvent(t, {bubbles:true, cancelable:true, view:window, clientX:x, clientY:y}));
        });
        return;
    }
    var el = document.querySelector('.arrow-right');
    if (el) {
        var r2 = el.getBoundingClientRect();
        var x2 = r2.x + r2.width * 0.75, y2 = r2.y + r2.height * 0.5;
        ['pointerdown','mousedown','pointerup','mouseup','click'].forEach(function(t){
            el.dispatchEvent(new MouseEvent(t, {bubbles:true, cancelable:true, view:window, clientX:x2, clientY:y2}));
        });
    }
    """

    PREV_PAGE_JS = """
    var c = document.querySelector('.ps-container');
    if (c && c.scrollHeight > c.clientHeight + 50) {
        c.scrollTop = 0;
        return;
    }
    var cv = document.querySelector('canvas');
    if (cv) {
        var r = cv.getBoundingClientRect();
        var x = r.x + r.width * 0.08, y = r.y + r.height * 0.5;
        ['pointerdown','mousedown','pointerup','mouseup','click'].forEach(function(t){
            cv.dispatchEvent(new MouseEvent(t, {bubbles:true, cancelable:true, view:window, clientX:x, clientY:y}));
        });
        return;
    }
    var el = document.querySelector('.pageup') || document.querySelector('.arrow-left');
    if (el) {
        var r2 = el.getBoundingClientRect();
        var x2 = r2.x + r2.width * 0.25, y2 = r2.y + r2.height * 0.5;
        ['pointerdown','mousedown','pointerup','mouseup','click'].forEach(function(t){
            el.dispatchEvent(new MouseEvent(t, {bubbles:true, cancelable:true, view:window, clientX:x2, clientY:y2}));
        });
    }
    """

    # 从详情页Vue组件提取完整章节列表（含锁定状态）
    EPISODE_LIST_JS = """
    var items = document.querySelectorAll('.episode-list .list-item, .list-data .list-item');
    var r = [];
    for (var i = 0; i < items.length; i++) {
        var vm = items[i].__vue__;
        var ep = vm && vm.$props && vm.$props.episodeData;
        if (!ep || !ep.id) continue;
        var title = ((ep.short_title || '') + ' ' + (ep.title || '')).trim();
        r.push({
            id: ep.id,
            title: title || ('第' + (ep.ord || r.length + 1) + '话'),
            locked: !!items[i].querySelector('.lock-icon.locked'),
            ord: ep.ord || 0
        });
    }
    return r;
    """

    # 站点配置
    CONFIG = {
        'site_url': 'https://manga.bilibili.com/',
        'locators': {
            'search_result': 'css:a[href*="/detail/mc"]',
            'cover_image': 'css:.manga-cover img',
            'chapter_item': 'css:.episode-list .list-item, .list-data .list-item',
            'chapter_image': None,  # blob钩子模式不使用img元素
        },
        'image_attr': 'src',
        'chapter_group_size': None,
        # 图片加密，启用浏览器渲染下载
        'browser_render': True,
        # blob钩子模式：翻页遍历阅读器，捕获解密后blob
        'render_mode': 'blob_hook',
        # 封面为明文图片，HTTP直下即可，无需浏览器提取
        'cover_via_browser': False,
        'blob_hook': {
            # 向后翻页（回到第1页用）
            'prev_page_js': PREV_PAGE_JS,
            # 向前翻页
            'next_page_js': NEXT_PAGE_JS,
            # 停滞兜底同样优先滚动（滚动模式下滚动即翻页）
            'stuck_next_js': NEXT_PAGE_JS,
            'page_info_js': PAGE_INFO_JS,
            'min_blob_size': 100,     # 捕获的blob全是真实页面(实测最小327B,纯白页680x190)
                            # 真实页面由提取时的createImageBitmap尺寸校验(>=300px宽)把关,
                            # 这里仅排除空blob,不能按大小过滤——小尺寸页面会被误杀
            'ready_wait': 8,          # 章节页加载等待秒数
            'page_interval': 0.8,     # 每次翻页间隔秒数
            'max_stuck': 6,           # 画布点击翻页实测稳定，容忍度可放宽
        },
    }

    HOME_MODE = 'recommendations'
    HEALTH_PROBE_KEYWORD = '海贼王'
    PREVIEW_REASON = '该站点章节图片经过加密，仅支持下载到本地后查看'
    # 下载走 downloader.py 的后台无头浏览器渲染（blob_hook / canvas 提取），不再拦截为外部浏览器。

    def __init__(self, crawler):
        super().__init__(crawler)
        self.crawler = crawler
        self.locators = crawler.locators
        self.image_attr = crawler.image_attr
        # 章节列表缓存：get_chapter_count 与 collect_chapters_images 共用一次Vue提取
        self._episodes = None

    def _site_id(self):
        return 'bilibili_crawler'

    @staticmethod
    def _absolute_url(base_url, href):
        if not href:
            return ''
        return urljoin(base_url, href if not href.startswith('//') else 'https:' + href)

    # 卡片里除了封面图，还可能混着排名/角标等小图（B站下发的 24×40 数字图），
    # URL 里的 @282w 这类尺寸后缀是区分两者的可靠依据
    _IMAGE_WIDTH_RE = re.compile(r'@(\d+)w')

    @classmethod
    def _image_width(cls, url):
        match = cls._IMAGE_WIDTH_RE.search(url or '')
        return int(match.group(1)) if match else 0

    @classmethod
    def _pick_cover_image(cls, card):
        """从卡片内的多张图里挑真正的封面：尺寸最大的一张，角标小图直接丢弃。"""
        images = card.get('images')
        if not isinstance(images, list):
            images = [card.get('image')] if isinstance(card.get('image'), dict) else []
        best = None
        for image in images:
            if not isinstance(image, dict):
                continue
            # 同一张图可能 src 是占位/角标、data-src 才是真封面，两个都参与比较
            for url in (image.get('src'), image.get('data-src')):
                url = str(url or '').strip()
                if not url:
                    continue
                width = cls._image_width(url)
                if 0 < width < 120:
                    continue
                if best is None or width > best[0]:
                    best = (width, url, image)
        if best is None:
            return {}
        return {'src': best[1], 'alt': best[2].get('alt', ''), 'title': best[2].get('title', '')}

    def _merge_cards(self, raw_cards, base_url):
        """按详情URL合并同一卡片的图片链接与标题链接，优先保留非空真实标题/封面。"""
        merged = {}
        order = []
        for card in raw_cards:
            if not isinstance(card, dict):
                continue
            detail_url = self._absolute_url(base_url, str(card.get('href') or ''))
            match = re.search(r'/detail/mc(\d+)', detail_url)
            if not match:
                continue
            comic_id = match.group(1)
            image = self._pick_cover_image(card)
            raw_title = ''
            for value in (card.get('text', ''), card.get('title', ''), image.get('alt', ''), image.get('title', '')):
                value = ' '.join(str(value).split())
                if value:
                    raw_title = value
                    break
            title = raw_title or ('mc' + comic_id)
            real_title = bool(raw_title)
            cover_url = self._absolute_url(base_url, image.get('src'))
            if detail_url not in merged:
                merged[detail_url] = [comic_id, title, detail_url, cover_url, real_title]
                order.append(detail_url)
            else:
                entry = merged[detail_url]
                if not entry[4] and real_title:
                    entry[1] = title
                    entry[4] = True
                if not entry[3] and cover_url:
                    entry[3] = cover_url
        return [(merged[u][0], merged[u][1], merged[u][2], merged[u][3]) for u in order]

    def _cards(self, html, base_url):
        parser = _CardParser()
        parser.feed(html or '')
        return self._merge_cards(parser.cards, base_url)

    def _browser_cards(self, base_url):
        tab = getattr(self.crawler, 'tab', None)
        if tab is None or not hasattr(tab, 'run_js'):
            return []
        raw_cards = tab.run_js("""
        var result = [];
        function score(img) {
            // 未加载的懒加载封面 naturalWidth 还是 0，改用 URL 里的 @282w 后缀和布局尺寸判断大小
            var size = 0;
            [img.getAttribute('src'), img.getAttribute('data-src')].forEach(function (url) {
                var match = /@(\\d+)w/.exec(url || '');
                if (match) size = Math.max(size, parseInt(match[1], 10));
            });
            var rect = img.getBoundingClientRect();
            return Math.max(size, Math.round(Math.max(0, rect.width)));
        }
        document.querySelectorAll('a[href*="/detail/mc"]').forEach(function (a) {
            var best = null, bestScore = -1;
            a.querySelectorAll('img').forEach(function (img) {
                var value = score(img);
                if (value > bestScore) { bestScore = value; best = img; }
            });
            // 排名/角标小图（B站下发的 24×40 数字图）不是封面，宁可不显示
            if (bestScore >= 0 && bestScore < 120) best = null;
            result.push({href: a.getAttribute('href') || '', text: (a.innerText || '').trim(),
                title: a.getAttribute('title') || '', image: best ? {
                    src: best.getAttribute('src') || best.getAttribute('data-src') || '',
                    alt: best.getAttribute('alt') || '', title: best.getAttribute('title') || ''
                } : {}});
        });
        return result;
        """)
        return self._merge_cards(raw_cards if isinstance(raw_cards, list) else [], base_url)

    def _summary(self, comic_id, title, detail_url, cover_url):
        cover = ImageRef(url=cover_url, referer=self.SITE_URL,
                         source_urls={'detail_url': detail_url, 'cover_url': cover_url}) if cover_url else None
        return ComicSummary(site_id=self._site_id(), comic_ref=encode_ref(detail_url), title=title,
                            cover=cover, cover_url=cover_url, detail_url=detail_url,
                            source_urls={'detail_url': detail_url, 'cover_url': cover_url})

    def _fetch_html(self, url, mode='browser', wait_xpath=None, scroll_times=0):
        fetch_html = getattr(self.crawler, 'fetch_html', None)
        if callable(fetch_html):
            return fetch_html(url, mode=mode, wait_xpath=wait_xpath, scroll_times=scroll_times)
        tab = self.crawler.tab
        tab.get(url)
        if wait_xpath:
            selector = wait_xpath if ':' in wait_xpath[:8] else 'css:' + wait_xpath
            try:
                tab.ele(selector, timeout=15)
            except Exception:
                pass
            time.sleep(1)
        return getattr(tab, 'html', '')

    def get_home_feed(self, page=1):
        url = self.SITE_URL
        try:
            html = self._fetch_html(url, mode='browser', wait_xpath='a[href*="/detail/mc"]', scroll_times=2)
            # 优先用页面里实测的图片尺寸挑封面：B站有的卡片会把排名/角标小图放在封面位置，
            # 只按 HTML 里的 <img> 顺序解析会把 24×40 的数字小图当成封面放大显示
            cards = []
            try:
                cards = self._browser_cards(url)
            except _browse_failures():
                cards = []
            if not cards:
                cards = self._cards(html, url)
        except _browse_failures():
            # 首页推荐只是锦上添花：浏览器断连/页面结构变化时降级为"可直接搜索"
            cards = []
        items = [HomeItem(title=title, comic_ref=encode_ref(detail_url), detail_url=detail_url,
                          cover=ImageRef(url=cover, referer=self.SITE_URL,
                                         source_urls={'home_url': url, 'cover_url': cover}) if cover else None,
                          cover_url=cover, source_urls={'home_url': url, 'detail_url': detail_url,
                                                        'cover_url': cover})
                 for _comic_id, title, detail_url, cover in cards]
        if not items:
            return HomeFeed(site_id=self._site_id(), home_url=url, status='search_only', sections=[],
                            notice='未解析到首页推荐，可直接搜索漫画', source_urls={'home_url': url})
        return HomeFeed(site_id=self._site_id(), home_url=url, status='ok',
                        sections=[HomeSection(id='recommendations', title='推荐', layout='grid', items=items,
                                              source_urls={'home_url': url})], source_urls={'home_url': url})

    def search_comics(self, keyword, page=1):
        url = 'https://manga.bilibili.com/search?keyword=%s' % quote(keyword)
        try:
            html = self._fetch_html(url, mode='browser', wait_xpath='a[href*="/detail/mc"]', scroll_times=1)
            cards = self._cards(html, url)
            if not cards:
                cards = self._browser_cards(url)
        except _browse_failures() as exc:
            raise BrowseError('SITE_ERROR', '搜索页加载失败（浏览器页面可能已断开）：%s' % exc) from exc
        items = [self._summary(comic_id, title, detail_url, cover)
                 for comic_id, title, detail_url, cover in cards]
        return PageResult(site_id=self._site_id(), items=items, page=page, has_more=False,
                          source_url=url, source_urls={'search_url': url})

    def _resolve_detail_url(self, comic_ref):
        try:
            decoded = decode_ref(comic_ref)
        except ValueError:
            decoded = comic_ref
        match = re.search(r'(?:/detail/)?mc(\d+)', decoded)
        if not match and decoded.isdigit():
            match = re.search(r'(\d+)', decoded)
        if not match:
            raise ValueError('invalid bilibili comic reference')
        comic_id = match.group(1)
        return comic_id, 'https://manga.bilibili.com/detail/mc' + comic_id

    def _detail_metadata(self, tab, detail_url):
        metadata = tab.run_js("return window.__bilibili_detail__ || null;")
        if not isinstance(metadata, dict):
            metadata = {}
        title = str(metadata.get('title') or '').strip()
        cover_url = self._absolute_url(detail_url, str(metadata.get('cover') or ''))
        if not cover_url:
            cover_url = self.get_cover_image(tab) or ''
        if not title:
            title = str(getattr(tab, 'title', '') or '').strip()
        return metadata, title, cover_url

    def get_comic_detail(self, comic_ref):
        comic_id, detail_url = self._resolve_detail_url(comic_ref)
        self._reset_episodes_cache()
        tab = self.crawler.tab
        tab.get(detail_url)
        metadata, title, cover_url = self._detail_metadata(tab, detail_url)
        title = title or 'mc' + comic_id
        title = re.sub(r'\s*-\s*漫画全集在线观看\s*-\s*哔哩哔哩漫画\s*$', '', title).strip() or title
        episodes = self._get_episode_list(tab)
        chapters = []
        for index, episode in enumerate(episodes, 1):
            episode_id = str(episode.get('id', ''))
            if not episode_id:
                continue
            chapter_url = 'https://manga.bilibili.com/mc%s/%s' % (comic_id, episode_id)
            chapter_title = str(episode.get('title') or '第%d话' % index).strip() or '第%d话' % index
            if re.fullmatch(r'\d+(?:\.\d+)?', chapter_title):
                chapter_title = '第%s话' % (chapter_title.lstrip('0') or '0')
            chapters.append(ChapterRef(chapter_ref=encode_ref(chapter_url), index=index, title=chapter_title,
                                       url=chapter_url, locked=bool(episode.get('locked')),
                                       source_urls={'chapter_url': chapter_url, 'detail_url': detail_url}))
        cover = ImageRef(url=cover_url, referer=self.SITE_URL,
                         source_urls={'detail_url': detail_url, 'cover_url': cover_url}) if cover_url else None
        return ComicDetail(site_id=self._site_id(), comic_ref=encode_ref(detail_url), title=title,
                           cover=cover, cover_url=cover_url, detail_url=detail_url,
                           author=str(metadata.get('author') or ''), description=str(metadata.get('description') or ''),
                           tags=list(metadata.get('tags') or []), chapters=chapters,
                           preview_supported=False, preview_reason=self.PREVIEW_REASON,
                           source_urls={'detail_url': detail_url, 'cover_url': cover_url})

    def list_chapters(self, comic_ref):
        return self.get_comic_detail(comic_ref).chapters

    def get_chapter_images(self, chapter_ref):
        try:
            chapter_url = decode_ref(chapter_ref)
        except ValueError:
            chapter_url = chapter_ref
        return ChapterImages(site_id=self._site_id(), chapter_ref=chapter_ref, images=[], total=0,
                             preview_supported=False, reason=self.PREVIEW_REASON,
                             source_urls={'chapter_url': chapter_url})

    def build_download_plan(self, comic, chapters, progress_cb=None):
        plans = []
        total = len(chapters)
        for done, chapter in enumerate(chapters, 1):
            plans.append({'chapter_num': chapter.index, 'title': chapter.title, 'herf_list': [],
                          'url': chapter.url, 'index': chapter.index})
            if progress_cb is not None:
                progress_cb(done, total)
        return plans

    def _reset_episodes_cache(self):
        """搜索/切换漫画后清空章节缓存"""
        self._episodes = None

    def get_cover_image(self, target_comic_tab):
        """封面图片URL（明文，可HTTP直下）"""
        try:
            img_ele = target_comic_tab.ele(self.locators['cover_image'], timeout=15)
            cover_url = img_ele.attr('src') or img_ele.attr('data-src')
            if cover_url and cover_url.startswith('//'):
                cover_url = 'https:' + cover_url
            print(f"封面图片URL: {cover_url}")
            return cover_url
        except Exception as e:
            print(f"获取封面图片失败: {e}")
            return None

    def _wait_detail_ready(self, tab, timeout=20):
        """条件等待详情页就绪（章节列表出现），替代固定sleep"""
        try:
            items = tab.eles(self.locators['chapter_item'], timeout=timeout)
            if items:
                return
        except Exception:
            pass
        time.sleep(2)  # 兜底短等

    def search_comic(self, comic_name, comic_id=None):
        """站内搜索，打开第一个结果的详情页"""
        self._reset_episodes_cache()
        if comic_id:
            detail_url = f"https://manga.bilibili.com/detail/mc{comic_id}"
            print(f"直接打开详情页: {detail_url}")
            target_comic_tab = self.crawler.page.new_tab(detail_url)
            self._wait_detail_ready(target_comic_tab)
            return target_comic_tab

        search_url = f"https://manga.bilibili.com/search?keyword={quote(comic_name)}"
        print(f"正在搜索漫画: {comic_name}")
        print(f"搜索URL: {search_url}")

        self.crawler.tab.get(search_url)
        # 条件等待搜索结果出现，替代固定sleep
        self.crawler.tab.ele('css:a[href*="/detail/mc"]', timeout=15)

        # 提取第一个有效的详情页链接（去重、跳过空文本容器）
        href = self.crawler.tab.run_js("""
        var cards = document.querySelectorAll('a[href*="/detail/mc"]');
        for (var i = 0; i < cards.length; i++) {
            var href = cards[i].getAttribute('href');
            var text = (cards[i].innerText || '').trim();
            if (href && text) return href;
        }
        return cards.length ? cards[0].getAttribute('href') : null;
        """)

        if not href:
            print("未找到搜索结果")
            return None

        if not href.startswith('http'):
            href = f"https://manga.bilibili.com{href}"
        print(f"搜索结果链接: {href}")

        target_comic_tab = self.crawler.page.new_tab(href)
        self._wait_detail_ready(target_comic_tab)
        return target_comic_tab

    def get_chapter_count(self, target_comic_tab):
        """获取章节数（取完整Vue章节数据长度，非DOM可见项，可靠且快）"""
        try:
            episodes = self._ensure_episodes(target_comic_tab)
            count = len(episodes)
            print(f"检测到 {count} 个章节")
            return count
        except Exception as e:
            print(f"获取章节数失败: {e}")
            return 0

    def _ensure_episodes(self, target_comic_tab):
        """获取并缓存完整章节列表（Vue组件提取，一次性JS查询）"""
        if self._episodes is None:
            self._episodes = self._get_episode_list(target_comic_tab)
        return self._episodes

    def _get_episode_list(self, target_comic_tab):
        """从详情页Vue组件提取完整章节列表

        Returns:
            [{'id': ep_id, 'title': str, 'locked': bool}, ...]
        """
        episodes = target_comic_tab.run_js(self.EPISODE_LIST_JS)
        if not isinstance(episodes, list):
            print("提取章节列表失败")
            return []
        # 兜底：Vue提取失败时用DOM顺序+点击链接
        if not episodes:
            print("Vue提取章节为空，尝试DOM链接兜底")
            links = target_comic_tab.run_js("""
            var r = [];
            var links = document.querySelectorAll('a[href*="/mc"]');
            for (var i = 0; i < links.length; i++) {
                var m = (links[i].getAttribute('href') || '').match(/\\/mc\\d+\\/(\\d+)/);
                if (m) r.push({id: parseInt(m[1]), title: (links[i].innerText || '').trim(), locked: false});
            }
            return r;
            """)
            episodes = links if isinstance(links, list) else []
        # Vue episodeData.ord is the true chapter order; DOM order can be newest-first.
        if any(isinstance(ep.get('ord'), (int, float)) and ep.get('ord', 0) > 0 for ep in episodes):
            indexed = list(enumerate(episodes))
            indexed.sort(key=lambda pair: (pair[1].get('ord') or 10 ** 9, pair[0]))
            episodes = [ep for _, ep in indexed]
        return episodes

    def _get_comic_id(self, target_comic_tab):
        """从详情页URL提取comic_id"""
        try:
            url = target_comic_tab.url
            m = re.search(r'/detail/mc(\d+)', url)
            if m:
                return m.group(1)
            m = re.search(r'/mc(\d+)', url)
            return m.group(1) if m else None
        except Exception:
            return None

    def collect_chapters_images(self, target_comic_tab, chapter_start=1, chapter_end=0, max_threads=3,
                                progress_callback=None):
        """收集章节信息。blob钩子模式下图片在downloader浏览器渲染阶段提取，
        此处仅构建章节URL列表"""
        comic_id = self._get_comic_id(target_comic_tab)
        if not comic_id:
            print("无法从URL提取comic_id")
            return []

        episodes = self._ensure_episodes(target_comic_tab)
        all_chapters_num = len(episodes)
        print(f"总章节数: {all_chapters_num}")

        if all_chapters_num == 0:
            print("未找到任何章节")
            return []

        actual_start = max(chapter_start, 1)
        actual_end = min(chapter_end, all_chapters_num) if chapter_end > 0 else all_chapters_num

        if actual_start > all_chapters_num:
            print(f"起始章节 {actual_start} 超过总章节数 {all_chapters_num}")
            return []

        print(f"将下载第 {actual_start}-{actual_end} 章，共 {actual_end - actual_start + 1} 章")

        all_chapters_data = []
        skipped_locked = 0
        for num in range(actual_start, actual_end + 1):
            ep = episodes[num - 1]
            if ep.get('locked'):
                skipped_locked += 1
                print(f"跳过锁定(付费/未解锁)章节 {num}: {ep['title']}")
                if progress_callback:
                    progress_callback()
                continue
            chapter_url = f"https://manga.bilibili.com/mc{comic_id}/{ep['id']}"
            all_chapters_data.append({
                'chapter_num': num,
                'url': chapter_url,
                'title': ep['title'],
                'herf_list': [],  # blob钩子模式下图片数量在下载时确定
            })
            if progress_callback:
                progress_callback()

        if skipped_locked:
            print(f"共跳过 {skipped_locked} 个锁定章节（登录并解锁后可编辑范围重试）")
        print(f"共收集 {len(all_chapters_data)} 个可下载章节")
        return all_chapters_data

    def prepare_blob_download(self):
        """下载前置准备：清除站点阅读进度（indexedDB），保证章节从第1页开始

        由downloader浏览器渲染下载前调用一次
        """
        try:
            tab = self.crawler.tab
            tab.get('https://manga.bilibili.com/')
            time.sleep(2)  # 首页仅需能访问到indexedDB，无需等待完整渲染
            deleted = tab.run_js("""
            async function() {
                if (!indexedDB.databases) return [];
                var dbs = await indexedDB.databases();
                var deleted = [];
                for (var i = 0; i < dbs.length; i++) {
                    if (/PageHistory/i.test(dbs[i].name)) {
                        await new Promise(function(res) {
                            var req = indexedDB.deleteDatabase(dbs[i].name);
                            req.onsuccess = req.onerror = req.onblocked = res;
                        });
                        deleted.push(dbs[i].name);
                    }
                }
                return deleted;
            }
            """)
            print(f"已清除阅读进度存储: {deleted}")
        except Exception as e:
            print(f"清除阅读进度失败（不影响下载，翻页时会自动回退）: {e}")
