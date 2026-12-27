# -*- coding: utf-8 -*-
"""站点插件。"""
import time
import threading
from urllib.parse import quote, urlsplit, unquote
import re

import requests

from utils import is_normal_url
from downloader import get_system_proxy
from server.plugin_base import BrowseError, SitePlugin
from server.refs import decode_ref
from server.models import ChapterImages, ChapterRef, ComicDetail, ComicSummary, ImageRef, PageResult

try:
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import unpad
    _HAS_CRYPTO = True
except ImportError:
    _HAS_CRYPTO = False

class Manwa1Crawler(SitePlugin):
    """站点插件。"""

    # ========== 元数据 ==========
    SITE_NAME = '\u6f2b\u86d91'
    SITE_URL = 'https://www.manwacx.cc/'

    CATEGORIES = [
        {'id': 'rexue', 'name': '热血', 'url': 'https://www.manwacx.cc/cate/hotblooded'},
        {'id': 'xuanhuan', 'name': '玄幻', 'url': 'https://www.manwacx.cc/cate/xuanhuan'},
        {'id': 'lianai', 'name': '恋爱', 'url': 'https://www.manwacx.cc/cate/romance'},
        {'id': 'maoxian', 'name': '冒险', 'url': 'https://www.manwacx.cc/cate/adventure'},
        {'id': 'gufeng', 'name': '古风', 'url': 'https://www.manwacx.cc/cate/historical'},
        {'id': 'dushi', 'name': '都市', 'url': 'https://www.manwacx.cc/cate/urban'},
        {'id': 'chuanyue', 'name': '穿越', 'url': 'https://www.manwacx.cc/cate/transmigration'},
        {'id': 'qihuan', 'name': '奇幻', 'url': 'https://www.manwacx.cc/cate/fantasy'},
        {'id': 'gaoxiao', 'name': '搞笑', 'url': 'https://www.manwacx.cc/cate/comedy'},
        {'id': 'shaonan', 'name': '少男', 'url': 'https://www.manwacx.cc/cate/shounen'},
        {'id': 'zhandou', 'name': '战斗', 'url': 'https://www.manwacx.cc/cate/action'},
        {'id': 'chongsheng', 'name': '重生', 'url': 'https://www.manwacx.cc/cate/rebirth'},
        {'id': 'nixi', 'name': '逆袭', 'url': 'https://www.manwacx.cc/cate/counterattack'},
        {'id': 'baoxiao', 'name': '爆笑', 'url': 'https://www.manwacx.cc/cate/hilarious'},
        {'id': 'shaonian', 'name': '少年', 'url': 'https://www.manwacx.cc/cate/youth'},
        {'id': 'hougong', 'name': '\u540e\u5bab', 'url': 'https://www.manwacx.cc/cate/harem'},
        {'id': 'xitong', 'name': '系统', 'url': 'https://www.manwacx.cc/cate/system'},
        {'id': 'bl', 'name': '\x42\x4c', 'url': 'https://www.manwacx.cc/cate/bl'},
        {'id': 'hanman', 'name': '\u97e9\u6f2b', 'url': 'https://www.manwacx.cc/cate/manhwa'},
        {'id': 'taiwan', 'name': '\u53f0\u7248', 'url': 'https://www.manwacx.cc/cate/taiwanver'},
    ]
    CATEGORY_CONFIG = {'mode': 'http', 'link_contains': ['/comic/'], 'exclude_contains': ['/comic/image/'], 'scroll_times': 1}
    REQUIRES_LOGIN = False
    SUPPORTS_COOKIE_INPUT = False
    LOGIN_NOTE = "无需登录，可直接搜索与阅读"
    NEEDS_BROWSER = False
    HEALTH_PROBE_KEYWORD = '斗破'
    HOME_MODE = 'search_only'

    # ========== 配置 ==========
    CONFIG = {
        'site_id': 'manwa1_crawler',
        'site_url': 'https://www.manwacx.cc/',
        'locators': {
            'search_result': 'xpath:/html/body/div[2]/ul/li[1]//a[contains(@href, "/comic/")]',
            'cover_image': 'xpath://img[contains(@class, "comic-cover")]',
            'chapter_item': 'xpath://a[contains(@href, "/comic/")]',
        },
        'image_attr': 'data-src',
        'chapter_group_size': None,
        # 图片请求头：下载时自动带Referer
        'image_referer': 'https://www.manwacx.cc/',
        # 图片读取配置
        'decrypt': {
            'mode': 'aes_cbc',
            'key_utf8': '0B6666A0-BB59-1381-B746-a0E4C9AC',
            'convert': 'jpeg',
            'ext': 'jpg',
            'plain_passthrough': True,
        },
    }

    HEADERS = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36',
        'Accept-Encoding': 'gzip, deflate',
    }

    # 图片源（按优先级排列，逐个尝试）
    IMAGE_SOURCES = [
        'https://mwtuyi.cc',
        'https://tu.mwzu.cc',
        'https://mwtuwu.cc',
        'https://mwtuer.cc',
        'https://mwtusan.cc',
    ]

    # 可用 API 线路
    API_BASES = ['https://www.manwacx.cc']

    # 图片域名镜像：API 下发的图片域名可能 SSL 失效（HTTP 525/连接重置），
    # 下载器会按同样路径改写域名后重试
    CONFIG['image_sources'] = IMAGE_SOURCES

    def __init__(self, crawler):
        super().__init__(crawler)
        self.locators = crawler.locators
        self.image_attr = crawler.image_attr
        self._comic_info = None  # search_comic 的详情数据缓存
        self._system_proxy = None
        self._session = requests.Session()
        self._session.headers.update(self.HEADERS)
        self._api_base = None  # 探测到的可用 API 基础域名（缓存）
        self._known_comics = {}

    # ========== 内部工具 ==========

    def get_decryptor(self):
        """返回图片处理函数。"""
        key = '0B6666A0-BB59-1381-B746-a0E4C9AC'.encode('utf-8')[:32]

        def decrypt(data):
            if not _HAS_CRYPTO:
                raise RuntimeError('缺少依赖，请执行 pip install pycryptodome')
            if data[:4] == b'RIFF' or data[:3] == b'\xff\xd8' or data[:8] == b'\x89PNG':
                plain = data
            else:
                iv = data[:16]
                ciphertext = data[16:]
                cipher = AES.new(key, AES.MODE_CBC, iv)
                plain = unpad(cipher.decrypt(ciphertext), AES.block_size)
            # 统一输出 JPEG，保证扩展名一致
            try:
                from PIL import Image
                import io as _io
                img = Image.open(_io.BytesIO(plain))
                buf = _io.BytesIO()
                img.convert('RGB').save(buf, 'JPEG', quality=92)
                return buf.getvalue()
            except Exception as e:
                print(f"  ✗ 转码JPEG失败（保留原格式）: {e}")
                return plain

        return decrypt

    def _get_cookie_header(self):
        """从框架取已保存的Cookie字符串（用户GUI输入或文件加载）"""
        cookie_str = getattr(self.crawler, 'cookie_str', None)
        if cookie_str:
            return {'Cookie': cookie_str}
        return {}

    def _resolve_api_base(self):
        """探测可用的 API 基础域名（首个能返回 JSON 的域名）"""
        if self._api_base:
            return self._api_base
        for base in self.API_BASES:
            try:
                resp = self._session.get(
                    base + '/api/comic/chapter/info/2110710',
                    headers={**self.HEADERS, **self._get_cookie_header()},
                    timeout=8, proxies=self._proxies())
                if resp.status_code == 200 and resp.text.strip().startswith('{'):
                    self._api_base = base
                    print("API 线路可用: {}".format(base))
                    return base
            except Exception:
                continue
        # 全部失败则退回第一个域名（后续请求会抛异常）
        return self.API_BASES[0]

    def _proxies(self):
        """直连优先，失败回退系统代理"""
        try:
            if self._system_proxy is None:
                self._system_proxy = get_system_proxy()
            if self._system_proxy:
                return self._system_proxy
        except Exception:
            pass
        return None

    def _fetch_json(self, path, params=None, retries=3, timeout=20):
        """GET JSON API（自动尝试可用线路）"""
        base = self._resolve_api_base()
        last_err = None
        for attempt in range(retries):
            try:
                resp = self._session.get(
                    base + path, params=params, headers={**self.HEADERS, **self._get_cookie_header()},
                    timeout=timeout, proxies=self._proxies())
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict) and data.get('code') == 200:
                        return data
                    last_err = f'code={data.get("code")}'
                else:
                    last_err = f'status={resp.status_code}'
            except Exception as e:
                last_err = str(e)[:80]
                # 当前线路失败，切换下一线路重试
                self._api_base = None
                base = self._resolve_api_base()
            if attempt < retries - 1:
                time.sleep(1)
        raise BrowseError('UPSTREAM', f'API请求失败 {path}: {last_err}')

    def search_comics(self, keyword, page=1):
        """Return all search results from the public manwacx API."""
        if page != 1:
            return PageResult(site_id=self._site_id(), items=[], page=page, has_more=False,
                              total=0, source_url=self.SITE_URL + 'api/search')
        data = self._fetch_json('/api/search', params={'keyword': keyword})
        if data.get('code') != 200:
            raise BrowseError('UPSTREAM', '搜索接口返回错误: {}'.format(data.get('code')))
        items = data.get('data', {}).get('list', []) or []
        search_url = self.SITE_URL.rstrip('/') + '/api/search?keyword=' + quote(str(keyword))
        summaries = []
        for item in items:
            comic_id = str(item.get('id', ''))
            if not comic_id:
                continue
            cover_url = item.get('cover') or ''
            tags = item.get('tags', [])
            if isinstance(tags, str):
                tags = [tag.strip() for tag in tags.split(',') if tag.strip()]
            elif not isinstance(tags, list):
                tags = []
            detail_url = self.SITE_URL.rstrip('/') + '/comic/' + comic_id
            self._known_comics[comic_id] = {
                'title': item.get('title') or item.get('alias') or ('漫画 ' + comic_id),
                'cover_url': cover_url,
                'author': item.get('author') or '',
                'tags': tags,
                'description': item.get('description') or '',
            }
            summaries.append(ComicSummary(
                site_id=self._site_id(), comic_ref=comic_id,
                title=self._known_comics[comic_id]['title'],
                cover=ImageRef(url=cover_url, referer=self.CONFIG['image_referer'], kind='http', decrypt=self.CONFIG['decrypt']) if cover_url else None,
                cover_url=cover_url, detail_url=detail_url, tags=tags,
                subtitle=item.get('author') or '',
                source_urls={'search_url': search_url, 'detail_url': detail_url, 'cover_url': cover_url},
            ))
        return PageResult(site_id=self._site_id(), items=summaries, page=1,
                          has_more=False, total=data.get('data', {}).get('total'),
                          source_url=search_url, source_urls={'search_url': search_url})

    def _comic_id(self, comic_ref):
        """Normalize an id, comic path, comic URL, or encoded ref to a numeric id."""
        value = unquote(str(comic_ref)).strip()
        match = re.search(r'/comic/(\d+)', value)
        if match:
            return match.group(1)
        if re.fullmatch(r'\d+', value):
            return value
        # 分类页等入口下发的引用是 base64 编码的详情页地址
        try:
            decoded = unquote(decode_ref(value)).strip()
        except ValueError:
            decoded = ''
        match = re.search(r'/comic/(\d+)', decoded)
        if match:
            return match.group(1)
        if re.fullmatch(r'\d+', decoded):
            return decoded
        raise BrowseError('INVALID_REF', '漫画引用必须包含数字 ID')

    def get_comic_detail(self, comic_ref):
        """Fetch chapters and map them to the shared detail contract."""
        comic_id = self._comic_id(comic_ref)
        data = self._fetch_json('/api/comic/{}/chapters'.format(comic_id))
        if data.get('code') != 200:
            raise BrowseError('UPSTREAM', '章节接口返回错误: {}'.format(data.get('code')))
        known = self._known_comics.get(comic_id, {})
        if not known:
            try:
                info = self._fetch_json('/api/comic/{}'.format(comic_id))
                raw_info = info.get('data') if isinstance(info, dict) else None
                if isinstance(raw_info, dict) and raw_info:
                    raw_tags = raw_info.get('tags') or []
                    if isinstance(raw_tags, str):
                        raw_tags = [tag.strip() for tag in raw_tags.split(',') if tag.strip()]
                    elif not isinstance(raw_tags, list):
                        raw_tags = []
                    known = {
                        'title': raw_info.get('title') or raw_info.get('alias') or '漫画 ' + comic_id,
                        'cover_url': raw_info.get('cover') or '',
                        'author': raw_info.get('author') or '',
                        'tags': raw_tags,
                        'description': raw_info.get('description') or '',
                    }
                    self._known_comics[comic_id] = known
            except Exception:
                known = {}
        raw_chapters = data.get('data', {}).get('list', []) or []
        raw_chapters.sort(key=lambda item: item.get('sortId', 0))
        chapters = []
        for index, chapter in enumerate(raw_chapters, 1):
            cid = str(chapter.get('id', ''))
            if not cid:
                continue
            title = self._best_title(chapter.get('title'), chapter.get('name'), chapter.get('chapter_name'), '第{}话'.format(index))
            chapter_url = self.SITE_URL.rstrip('/') + '/comic/{}/{}'.format(comic_id, cid)
            chapters.append(ChapterRef(
                chapter_ref=cid, index=index, title=title, url=chapter_url,
                locked=bool(chapter.get('isVip')) or bool(chapter.get('coin', 0)),
                image_count=chapter.get('picCount') or 0,
                source_urls={'chapter_url': chapter_url, 'chapters_url': self.SITE_URL.rstrip('/') + '/api/comic/{}/chapters'.format(comic_id)},
            ))
        detail_url = self.SITE_URL.rstrip('/') + '/comic/' + comic_id
        cover_url = known.get('cover_url', '')
        return ComicDetail(
            site_id=self._site_id(), comic_ref=comic_id,
            title=known.get('title') or '漫画 ' + comic_id,
            cover=ImageRef(url=cover_url, referer=self.CONFIG['image_referer'], kind='http', decrypt=self.CONFIG['decrypt']) if cover_url else None,
            cover_url=cover_url, detail_url=detail_url, author=known.get('author', ''),
            description=known.get('description', ''), tags=known.get('tags', []),
            chapters=chapters, preview_supported=True,
            source_urls={'detail_url': detail_url, 'chapters_url': self.SITE_URL.rstrip('/') + '/api/comic/{}/chapters'.format(comic_id)},
        )

    def get_chapter_images(self, chapter_ref):
        """Return image references for a chapter id."""
        value = unquote(str(chapter_ref)).strip()
        cid = value.rsplit(':', 1)[-1].rsplit('/', 1)[-1]
        if not cid.isdigit():
            raise BrowseError('INVALID_REF', '章节引用必须包含数字 ID')
        urls = self.get_chapter_image_urls(cid)
        images = [ImageRef(url=url, referer=self.CONFIG['image_referer'], kind='http', decrypt=self.CONFIG['decrypt']) for url in urls]
        return ChapterImages(site_id=self._site_id(), chapter_ref=str(chapter_ref), images=images,
                             total=len(images), preview_supported=True,
                             source_urls={'chapter_ref': str(chapter_ref), 'image_urls': urls})

    # ========== 必须实现的方法 ==========

    def search_comic(self, comic_name, comic_id=None):
        """搜索漫画并获取详情数据，返回详情信息 dict（纯 requests）"""
        if comic_id:
            data = self._fetch_json(f'/api/comic/{comic_id}/chapters')
            list_data = data.get('data', {}).get('list', [])
            if not list_data:
                raise Exception(f"未找到漫画ID {comic_id} 的章节")
            title = comic_name
            cover_url = ''
        else:
            print(f"正在搜索漫画: {comic_name}")
            data = self._fetch_json('/api/search', params={'keyword': comic_name})
            results = data.get('data', {}).get('list', [])
            if not results:
                raise Exception(f"搜索 '{comic_name}' 未找到结果")
            item = results[0]
            comic_id = item.get('id')
            title = item.get('title') or item.get('alias') or comic_name
            cover_url = item.get('cover', '')
            print(f"搜索结果: {title} (id={comic_id})")

        # 获取章节列表
        data = self._fetch_json(f'/api/comic/{comic_id}/chapters')
        raw_list = data.get('data', {}).get('list', [])
        # 按 sortId 升序（旧→新）
        raw_list.sort(key=lambda x: x.get('sortId', 0))

        chapters = []
        for i, ch in enumerate(raw_list, 1):
            cid = ch.get('id')
            ch_title = ch.get('title') or ''
            chapters.append({
                'id': cid,
                'cid': cid,
                'num': i,
                'title': ch_title,
                'url': f"/comic/{comic_id}/{cid}",
            })

        print(f"漫画标题: {title}, 章节数: {len(chapters)}")

        self._comic_info = {
            'comic_id': str(comic_id),
            'title': title,
            'cover_url': cover_url,
            'chapters': chapters,
        }
        return self._comic_info

    def get_chapter_count(self, target_comic_tab):
        """获取章节总数（target_comic_tab 为 search_comic 返回的详情信息 dict）"""
        if self._comic_info:
            return len(self._comic_info['chapters'])
        return 0

    def get_chapter_image_urls(self, cid, total_hint=None):
        """按章节标识分页获取图片列表。"""
        urls = []
        try:
            page = 1
            while True:
                data = self._fetch_json(
                    f'/api/comic/image/{cid}',
                    params={
                        'page': page,
                        'page_size': 100,
                    })
                if data.get('code') != 200:
                    raise BrowseError('UPSTREAM', '图片接口返回错误: {}'.format(data.get('code')))
                d = data.get('data', {})
                images = d.get('images', []) or []
                for img in images:
                    u = img.get('url', '')
                    if u and is_normal_url(u):
                        urls.append(u)
                pagination = d.get('pagination', {}) or {}
                total = pagination.get('total', 0)
                total_pages = pagination.get('total_pages', 1) or 1
                if page >= total_pages or not images or (total and len(urls) >= total):
                    break
                page += 1
        except BrowseError:
            raise
        except Exception as e:
            print(f"获取章节图片URL失败 cid={cid}: {e}")
            return []
        return urls

    def collect_chapters_images(self, target_comic_tab, chapter_start=1, chapter_end=0,
                                max_threads=3, progress_callback=None):
        """收集指定章节范围内的所有图片URL（纯requests，多线程）"""
        if not self._comic_info:
            print("缺少漫画详情数据，请先 search_comic")
            return []

        chapters = self._comic_info['chapters']
        all_chapters_num = len(chapters)
        print(f"总章节数: {all_chapters_num}")

        if all_chapters_num == 0:
            print("未找到任何章节")
            return []

        actual_start = max(chapter_start, 1)
        actual_end = min(chapter_end, all_chapters_num) if chapter_end > 0 else all_chapters_num

        if actual_start > all_chapters_num:
            print(f"起始章节 {actual_start} 超过总章节数 {all_chapters_num}")
            return []

        print(f"将收集第 {actual_start}-{actual_end} 章，共 {actual_end - actual_start + 1} 章")

        all_chapters_data = []
        lock = threading.Lock()
        total = actual_end - actual_start + 1
        done = [0]

        def worker(chapter):
            try:
                urls = self.get_chapter_image_urls(chapter['cid'])
                with lock:
                    all_chapters_data.append({
                        'chapter_num': chapter['num'],
                        'title': chapter.get('title', ''),
                        'herf_list': urls,
                        'url': self._resolve_api_base() + chapter['url'],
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
                        'url': self._resolve_api_base() + chapter['url'],
                    })
                    done[0] += 1
                    if progress_callback:
                        progress_callback()

        threads = []
        for idx in range(actual_start - 1, actual_end):
            chapter = chapters[idx]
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
        """返回封面地址。"""
        if self._comic_info:
            return self._comic_info.get('cover_url') or None
        return None
