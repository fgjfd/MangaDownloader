# 新站点爬虫开发指南

本文档记录「通用漫画下载器」新增/适配站点时的标准流程、插件契约和常见坑。实际代码放在 `sites_data/<site_id>_crawler.py`，单文件自包含，兼容 Python 3.8。

## 1. 开始前检查

1. 用浏览器/开发者工具查看站点：首页推荐、搜索、漫画详情、章节目录、阅读页、图片请求。
2. 判断抓取模式：
   - 页面 HTML 直接包含数据：用 Request（`NEEDS_BROWSER = False`）。
   - 数据由 JS 动态渲染/解密/点击分组：用浏览器自动化（`NEEDS_BROWSER = True`），不要为了省事把所有站点都写成浏览器模式。
3. 检查是否需要登录：
   - 只要站点存在**部分章节需要会员/VIP/付费/登录**才能看，就标记 `REQUIRES_LOGIN = True`，即使免费章节可浏览。
   - 需要用户填 Cookie 的站点同时设置 `SUPPORTS_COOKIE_INPUT = True`。
   - 无需登录的站点：`REQUIRES_LOGIN = False`；可选 Cookie 时写 `SUPPORTS_COOKIE_INPUT = True` 并在 `LOGIN_NOTE` 说明。
4. 检查图片是否直接可下：是否需要 `Referer`、Cookie、是否 AES 加密、是否只能浏览器渲染。
5. 检查站点是否有地区/VPN 限制；不可用站点不要自动删除插件，保留给健康检测和用户手动重试。

## 2. 最小插件结构

```python
# -*- coding: utf-8 -*-
from server.models import (
    ChapterImages, ChapterRef, ComicDetail, ComicSummary,
    HomeFeed, HomeItem, HomeSection, ImageRef, PageResult,
)
from server.plugin_base import BrowseError, SitePlugin


class ExampleCrawler(SitePlugin):
    SITE_NAME = '示例漫画'
    SITE_URL = 'https://example.com/'
    REQUIRES_LOGIN = False
    SUPPORTS_COOKIE_INPUT = False
    LOGIN_NOTE = '免登录可用；公开章节可直接浏览、搜索与下载，无需填写 Cookie'
    NEEDS_BROWSER = False
    HOME_MODE = 'recommendations'   # 或 'search_only'
    HEALTH_PROBE_KEYWORD = '斗破苍穹'

    CATEGORIES = [
        {'id': 'rexue', 'name': '热血', 'url': 'https://example.com/category/rexue'},
    ]
    CATEGORY_CONFIG = {'mode': 'http', 'link_contains': ['/comic/']}

    CONFIG = {
        'site_id': 'example_crawler',
        'site_url': SITE_URL,
        'locators': {
            'search_result': 'xpath://a[contains(@class,"comic-card")]',
            'chapter_item': 'xpath://div[contains(@class,"chapter-list")]//a[contains(@href,"/chapter/")]',
            'chapter_image': 'xpath://img[contains(@class,"reader-img")]',
        },
        'image_attr': 'data-original',
        'image_referer': 'https://example.com/',
        'chapter_group_size': None,
    }

    def get_home_feed(self, page=1): ...
    def search_comics(self, keyword, page=1): ...
    def get_comic_detail(self, comic_ref): ...
    def list_chapters(self, comic_ref):
        return self.get_comic_detail(comic_ref).chapters
    def get_chapter_images(self, chapter_ref): ...
```

如果只做简单 XPath 页面，可只配置 `CONFIG['browse']` 交给默认实现；复杂站点（Vue/Nuxt/接口/解密/分组）重写上述方法。详细字段可参考 `.opencode/skills/comic-site-crawler/` 和 `docs/AI_API.md`。

## 3. 标准方法契约

### 首页推荐 `get_home_feed(page=1)`
- 返回 `HomeFeed`，分区 `sections` 内是 `HomeItem`。
- 每项必须有 `title`、`comic_ref`、`detail_url`、封面 `cover`/`cover_url`、`source_urls`。
- 没有首页推荐或解析失败时返回 `status='search_only'` 或 `'error'`，不要伪造推荐数据。
- 同一漫画在不同分区重复时，服务端/前端会按 `comic_ref` 去重，但插件自身也应尽量保证稳定。

### 搜索 `search_comics(keyword, page=1)`
- 返回 `PageResult(items=[ComicSummary...])`。
- 标题优先取卡片真实标题（`title` 属性、漫画名节点、`img alt`）；如果卡片同时显示“更新至 123 话/全 531 话”，不要把它当漫画名。
- `comic_ref` 用 `encode_ref(detail_url)`，或者站点原生 ID（但详情方法要能还原）。

### 详情/章节 `get_comic_detail(comic_ref)`、`list_chapters(comic_ref)`
- 返回 `ComicDetail`，章节列表为 `ChapterRef`，索引从 1 连续递增。
- 标题优先 `h1` / 详情标题，不要取 `title` 标签里带站点后缀的长标题，必要时清理。
- 章节顺序必须是“第 1 章 → 最后 1 章”，除非前端明确切换倒序。
- 章节项包含：`chapter_ref`、`index`、`title`、`url`、`locked`、`source_urls`。
- 付费/VIP/会员锁定章节标记 `locked=True`，供前端禁用选择。

#### 章节解析硬性规则（重点）

> **只解析“章节目录”，不要解析“最新章节”快捷区，也不要把两块内容合并。**

很多站点详情页同时存在两块章节区：

```html
<div class="section-title">最新章节</div>
<div class="switch-books">            <!-- 最新 N 话，通常从新到旧，可能含重复“阅读” -->
  <a class="comics-chapters__item" href="/chook/99">最新公告</a>
  <a class="comics-chapters__item" href="/chook/3">第3话</a>
</div>

<div class="section-title">章节目录</div>
<div class="switch-books list">       <!-- 完整目录，通常从旧到新 -->
  <a class="comics-chapters__item" href="/chook/1">第1话</a>
  <a class="comics-chapters__item" href="/chook/2">第2话</a>
  <a class="comics-chapters__item" href="/chook/3">第3话</a>
</div>
```

错误做法：
- 直接用 `//a[contains(@class,"comics-chapters__item")]` 扫全页，会把“最新章节”和“章节目录”混在一起；
- 先去重再盲目 `reverse()`，会导致顺序错乱、公告/最新话插到开头。

正确做法：
1. 用容器限定选择器，只取完整目录，例如：
   ```python
   CHAPTER_CATALOG_XPATH = (
       '//div[contains(@class, "switch-books") and contains(@class, "list")]'
       '//a[contains(@class, "comics-chapters__item")]'
   )
   ```
2. 在目录容器内按 `href` 去重，**保持目录原始顺序**。
3. 只有确认站点目录本身是从新到旧时，才在插件中反转；反转逻辑必须写测试。
4. 用真实详情页检查：总数应等于“章节目录”数量，首项是第 1 话，末项是最后一话，且不包含“最新章节”区域独有的公告/快捷项。
5. 旧的 DrissionPage 方法（`get_chapter_count`、`_get_chapter_urls_from_page`）也必须使用限定目录的 locator，不能继续全页扫描。

拷贝漫画（`caigle_crawler.py`）就是这个坑的参考实现：`docs/CRAWLER_GUIDE.md` 中的示例与其实际 DOM 一致。

### 章节图片 `get_chapter_images(chapter_ref)`
- 返回 `ChapterImages`，图片列表为 `ImageRef`。
- SSR 明文图片：直接取真实懒加载属性（`data-original`/`data-src`/`src`），过滤占位图、Logo、广告。
- 需要防盗链时给图片 `referer`，并配置 `CONFIG['image_referer']`。
- 图片加密（AES-CBC 等）：配置 `CONFIG['decrypt']` 或在插件里解密，至少用真实图片字节验证前几个字节。
- 仅下载/浏览器渲染站点：设置 `preview_supported=False` 并给出 `reason`；需要浏览器渲染下载时设置 `CONFIG['browser_render']=True`、`render_mode='blob_hook'|'canvas'`。
- 图片 URL 必须绝对化（`urljoin`），去掉重复项，记录 `source_urls`。

### 旧 CLI 兼容方法
如站点还需要兼容旧调用，可保留 `search_comic`、`get_chapter_count`、`_get_chapter_urls_from_page`、`get_chapter_image_urls`、`collect_chapters_images` 等旧接口；但新 UI 主要走 `SitePlugin` 标准契约。

## 4. 登录与 Cookie

- 需要登录：`REQUIRES_LOGIN = True`；需要用户输入 Cookie：`SUPPORTS_COOKIE_INPUT = True`。
- 请求站点页面时读取框架注入的 `ctx.cookie_str`（或插件保存的 Cookie），不要自己弹浏览器窗口。
- Cookie 保存在本机应用目录 `cookies/<站点名>_cookie_str.txt`，重启/覆盖更新后仍保留。
- 保存/清除 Cookie 后，后端会清理该站点目录缓存；插件也可用 `_comic_cache_stale` 等方式让旧缓存失效。
- 会员章节：登录/会员 Cookie 可解锁的章节在详情中标记 `locked=False`；未登录或非会员标记 `locked=True`。
- 付费页面/试看页识别到限制时抛出 `AuthRequiredError('该章节需要登录或会员 Cookie')`，不要下载残缺的试看图片。

## 5. 反向引用与 URL 规范

- 推荐 `comic_ref = encode_ref(detail_url)`，`chapter_ref = encode_ref(chapter_url)`；插件方法内 `decode_ref` 还原。
- 所有相对 URL 用 `urljoin(base_url, href)` 绝对化；过滤 `javascript:`、`data:`、空链接。
- 站点有镜像域名时集中维护 `SITE_URL` 和候选域名列表，并在请求失败时切换。
- `source_urls` 记录来源：`home_url`、`search_url`、`detail_url`、`chapter_url`、`cover_url`、`image_url`。

## 6. 缓存与健康检查

- 首页/分类/详情由后端有 24 小时缓存；插件结构变更后如旧缓存包含错误数据，需在插件或 API 层使旧缓存失效（参考喜漫锁定详情、快看分类封面缓存清理）。
- 健康探测关键词 `HEALTH_PROBE_KEYWORD` 必须能在站点搜到结果。
- 运行单站健康检查：
  ```bash
  python -m server.health --site <site_id>_crawler --json docs/site-<id>.json
  ```
- 站点不可用（网络/改版）不要删除插件文件，健康面板会显示原因并允许重试。

## 7. 测试与验收

1. **离线单元测试**：在 `tests/test_plugin_<id>.py` 中用假 context 页面 HTML 覆盖：
   - 首页/搜索卡片去重与标题；
   - 详情标题、章节总数、章节顺序（首项第 1 话、末项最后话）；
   - 章节目录不含“最新章节”区域内容；
   - 图片 Referer、解密/预览失败原因、旧方法兼容。
2. **真实站点冒烟**：用 Requests/DrissionPage 实际抓一次详情和图片，确认标题、章数、首尾章、图片字节有效。
3. **Python 3.8 语法**：测试会用 `ast.parse(..., feature_version=(3, 8))` 检查部分插件，避免新语法。
4. **不要 import 相邻站点文件**；公共能力放 `server/plugin_support/`（`http.py`、`images.py`、`pagination.py`、`js.py`、`files.py`）。
5. **运行全量测试**：
   ```bash
   python -B -m pytest -q
   ```
   涉及前端改动时再执行前端类型检查、Vitest、Playwright E2E 与构建。

## 8. 常见坑清单

- [ ] 章节误抓“最新章节”快捷区，导致顺序错乱/多出公告。
- [ ] 目录本来从旧到新却反向 `reverse()`，或本来从新到旧却没反转。
- [ ] 搜索标题抓到“更新至 N 话/全 N 话”而不是漫画名。
- [ ] 把相对路径直接当绝对 URL 用。
- [ ] 图片 CDN 缺 Referer 导致 403/防盗链图。
- [ ] 懒加载图只抓 `src` 占位图，没有抓 `data-original`/`data-src`。
- [ ] 会员/VIP 章节未标记 `locked` 或 Cookie 解锁后旧缓存仍锁定。
- [ ] 用 `REQUIRES_LOGIN=False` 标记了存在会员专享章节的站点。
- [ ] 在插件里 import 相邻站点模块，导致单文件上传后失效。
- [ ] 用 Python 3.9+ 语法（类型联合 `|`、内置泛型等）破坏 Python 3.8 兼容。
