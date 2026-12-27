# 纯 Request 漫画网站爬取与验证指南

本文只介绍**纯 HTTP Request** 爬取动漫/漫画网站的方法：使用 `requests` 一类 HTTP 客户端获取页面、接口和图片，再在本地完成 HTML/JSON 解析与可逆解密。

本文不包含任何依赖浏览器渲染、执行站点 JavaScript 或浏览器下载通道的方案。

如果站点必须依赖这些能力才返回数据，应把该站点判为“纯 Request 不可适配”，不要伪造成功结果，也不要悄悄引入非 Request 方案。

---

## 1. 纯 Request 的边界

纯 Request 能处理的情况：

| 类型 | 数据来源 | 处理方式 |
|---|---|---|
| SSR HTML 站 | HTML 中直接包含漫画卡片、章节、图片地址 | `requests` 获取 HTML，`lxml` 用 XPath 解析 |
| JSON API 站 | 页面请求的后端接口直接返回 JSON | `requests` 请求接口，读取 JSON 字段 |
| HTML + 内联数据 | HTML 中的 `<script>` 内嵌 JSON、图片密文或参数 | 提取文本，用 Python 解析/解密 |
| 图片加密站 | 图片 URL 可通过 HTTP 下载，但字节被加密 | 下载字节，本地按算法解密后校验图片魔数 |
| 登录后公开内容 | 页面/接口需要手动提供的 Cookie 才能访问 | 通过 `Cookie` 请求头携带用户自己的 Cookie |

纯 Request 不能处理或不应处理的情况：

- 页面内容完全由前端 JavaScript 在访问接口后生成，且接口无法从 HTML/JS 源码中还原。
- 数据依赖不可还原的环境指纹或动态挑战，普通 HTTP 请求拿不到稳定响应。
- 加密算法位于高度混淆的 JS 虚拟机代码中，无法在不执行 JS 的前提下还原为 Python。
- HTTP 响应只有空壳或占位数据，没有任何可解析的正文、JSON 或图片字节。
- 需要绕过付费、会员、登录鉴权或访问限制的章节。遇到受限内容应标记 `locked=True`，必要时抛出 `AuthRequiredError`，不要绕过。

---

## 2. 只用 Request 做站点侦察

### 2.1 建立最小探测脚本

建议先用独立 Python 脚本验证站点，再写插件。脚本只使用 HTTP 请求，不执行站点 JS。

```python
import sys
from pathlib import Path

import requests
from lxml import html


UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)


def make_session(cookie: str = "") -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
    )
    if cookie:
        session.headers["Cookie"] = cookie
    return session


def probe(session: requests.Session, url: str, name: str) -> requests.Response:
    response = session.get(url, timeout=20)
    print("status=", response.status_code)
    print("final_url=", response.url)
    print("content_type=", response.headers.get("Content-Type"))
    print("encoding=", response.encoding, "apparent=", response.apparent_encoding)
    print("bytes=", len(response.content))

    out_dir = Path("samples")
    out_dir.mkdir(exist_ok=True)
    (out_dir / name).write_bytes(response.content)
    return response


if __name__ == "__main__":
    url = sys.argv[1]
    cookie = ""
    if len(sys.argv) > 2:
        cookie = sys.argv[2]
    session = make_session(cookie)
    response = probe(session, url, "page.bin")

    if "html" in (response.headers.get("Content-Type") or "").lower():
        tree = html.fromstring(response.content)
        print("title=", " ".join(tree.xpath("//title/text()")).strip())
```

不要把真实 Cookie 打印到终端、日志或提交到仓库。需要登录态时，从本机环境变量或本地文件读取。

### 2.2 必须探测的五类页面

按顺序确认每个站点的真实数据来源：

1. **首页推荐**
   - 首页 URL 是什么，是否有地区/移动端镜像。
   - 推荐区的真实卡片：标题、封面、详情链接。
   - 过滤广告、导航、分类链接、占位图、重复卡片。
   - 如果首页没有可用推荐，标记为仅搜索模式，不伪造推荐。

2. **搜索页/搜索接口**
   - 搜索 URL、关键词编码方式、分页参数。
   - 结果是否包含多条；每条的标题、封面、详情链接。
   - 是否存在无封面结果。搜索不能因为缺封面就丢弃结果。
   - 分页无更多结果时 `has_more=False`；接口不可用时明确报“不支持搜索”。

3. **漫画详情页**
   - 漫画标题、封面、作者、简介、状态、标签。
   - 章节目录容器：只取“完整章节目录”，不要把“最新章节”快捷区混进来。
   - 章节标题、章节链接、锁定/付费标记。
   - 章节顺序必须是阅读顺序“第 1 章 → 最后一章”；页面为倒序时再反转。
   - 按章节 URL 去重，去重后保持正确顺序。

4. **章节阅读页**
   - 图片列表来自 HTML、JSON 接口，还是内联加密参数。
   - 图片是否懒加载，真实属性可能是 `data-src`、`data-original`、`data-lazy-src`、`src`。
   - 图片 URL 是否需要拼 CDN 域名、章节 ID、页码。
   - 是否有广告图、Logo、占位图、UI 小图需要过滤。
   - 是否需要 `Referer` 才能访问图片。

5. **图片 URL 本身**
   - 直接 GET 图片 URL 的状态码、响应类型、大小。
   - 文件头是否是真实图片魔数。
   - 若为密文，先确认算法和密钥能否在本地纯 Python 还原。
   - 如果返回占位图或 HTML 错误页，记录下来，不能当图片成功。

### 2.3 用 Request 查找 API 和隐藏参数

不需要打开浏览器，只靠请求页面和读取源码即可：

1. 下载首页、详情页、章节页的 HTML。
2. 提取页面引用的 `<script src="...">`，逐个用 `requests` 下载 JS 文本。
3. 在 HTML 和 JS 文本中搜索：
   - `/api/`、`ajax`、`fetch(`、`axios`、`XMLHttpRequest`
   - `chapter`、`images`、`page`、`list`、`getInfo`
   - `url:`、`api:`、`baseURL`
   - `atob(`、`fromCharCode`、`AES`、`CryptoJS`、`decrypt`
4. 从 JS 源码提取接口 URL、请求方法、参数名、必需请求头、固定密钥/盐值。
5. 直接用 `requests.get()` / `requests.post()` 请求接口，保存 JSON 样本。
6. 如果接口返回密文，先在本地用 Python 还原算法，并用样本验证结果；无法还原时停止，不要让站点 JS 充当解码器。

JSON 接口探测示例：

```python
import requests

session = requests.Session()
session.headers.update(
    {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://example.com/",
        "Origin": "https://example.com",
    }
)

resp = session.get(
    "https://example.com/api/chapter",
    params={"comic_id": "123", "chapter_id": "456"},
    timeout=20,
)
print(resp.status_code, resp.headers.get("Content-Type"))
data = resp.json()
print(type(data), list(data)[:10])
```

需要 POST 时使用 `session.post(url, data=..., json=..., headers=...)`。先把接口请求参数、返回 JSON 层级和字段名记录下来，再写解析代码。

### 2.4 请求头、Cookie、代理和状态码

每个站点单独记录以下请求要素：

- URL、请求方法、查询参数或表单/JSON 请求体。
- `User-Agent`、`Accept`、`Accept-Language`。
- API 请求常需要 `Referer`、`Origin`、`X-Requested-With`。
- 登录态通过 `Cookie` 请求头传递；不要假设需要自动登录流程。
- 重定向后的最终地址（`response.url`）。
- 状态码：`200` 正常；`401/403` 检查鉴权、Referer、代理出口；`404` 检查 URL 规则；`429` 降低频率；`5xx` 重试并回退系统代理。
- 字符编码：优先 `Content-Type` 里的 `charset`，其次 HTML `<meta charset>`；`gb2312`/`gbk` 统一按 `gb18030` 解码；没有声明时用 UTF-8 并允许替换非法字符。

本项目的纯 Request 插件上下文 `ctx.fetch_html(url, mode="http")` 已经内置：

- 复用同一个 `requests.Session`。
- 默认浏览器 UA、中文语言头和 gzip/deflate 支持。
- 读取本机保存的 Cookie 字符串并附加 `Cookie` 头。
- 直连优先，请求异常或 5xx 时尝试系统代理。
- 按响应头/meta 自动解码，`gb2312`/`gbk` 按 `gb18030` 处理。
- 返回字符串，不返回浏览器对象。

但 `ctx.fetch_html()` 只封装 GET。接口需要 POST 或特殊请求头时，在插件内用 `requests.Session` 发 HTTP 请求，并自行设置超时、头、Cookie 和异常处理。

---

## 3. 解析与数据建模

### 3.1 HTML 解析

使用 `lxml.html` 时坚持：

- 先定位稳定容器，再取容器内字段，避免整页扫描误抓广告。
- 所有相对链接用 `urljoin(base_url, href)` 转绝对地址。
- 只接受 `http://` / `https://` 链接，过滤 `javascript:`、`data:`、空地址。
- 标题优先取真实漫画标题（`img@alt`、标题节点），不要把“更新至 123 话”“全 531 话”当漫画名。
- 图片地址按真实懒加载属性取：`data-src`、`data-original`、`data-lazy-src`、`data-r-src`、`src`。
- 文字做空白折叠，HTML 实体用解析器自动还原。
- 每个结果尽量保留 `source_urls`，记录数据来源页面/接口，方便排查。

章节解析重点：

```text
错误：直接取全页所有章节链接 → 混入“最新章节”快捷区和重复项
正确：只取完整章节目录容器 → 按 URL 去重 → 保持目录顺序
      只有确认目录本身从新到旧时才反转，反转后重新编号 1..N
```

### 3.2 JSON 解析

- 先确认成功字段（如 `code`/`status`/`success`），不能只看 HTTP 200。
- 空列表和请求失败要区分：没有结果返回空结果；接口报错明确抛错。
- 对每个漫画/章节/图片字段做类型兜底，但不要吞掉结构性错误。
- 记录接口 URL、参数和响应层级，方便站点改版后修复。

### 3.3 引用标识（ref）

本项目的 `server/refs.py` 使用无填充 base64url：

- 规则：`REF_RE = ^[A-Za-z0-9_-]{1,256}$`。
- 默认 `comic_ref = encode_ref(detail_url)`，`chapter_ref = encode_ref(chapter_url)`。
- 插件必须能用 `decode_ref()` 还原，或自己实现兼容的紧凑 ref 解析。
- URL 过长导致 `encode_ref()` 抛出 `ValueError("reference is too long")` 时：
  - 可改用站点原生 ID；
  - 或像 `sites_data/gmh_crawler.py` 一样，超长时只编码站内相对路径，再在插件内补回域名；
  - 不要截断 URL 导致不同章节碰撞。

### 3.4 错误语义

- 页面结构为空或关键容器不存在：抛出解析错误（如 `BrowseError("PARSE_EMPTY", ...)`），不要静默返回空成功。
- 搜索功能不可用：明确抛 `NotSupportedError("search")`。
- 受限/会员章节被访问：抛出 `AuthRequiredError(...)`，不要返回试看残图。
- 单章内容被屏蔽、超时、无图片：抛内容错误，由下载计划跳过该章而不是中断全部章节。
- 首页无推荐但搜索可用：`HomeFeed(status="search_only", ...)`，`sections=[]`。

---

## 4. 图片获取与本地解密

### 4.1 直接图片

纯 Request 模式下，插件只返回图片引用，实际图片请求由项目的 `ImageService` 用 HTTP 完成。

`ImageRef` 至少包含：

```python
ImageRef(
    url="https://cdn.example.com/comic/1/1.jpg",   # 绝对地址
    referer="https://example.com/",                # CDN 防盗链需要时填写
    decrypt=None,
    source_urls={"chapter_url": chapter_url, "image_url": image_url},
)
```

`ImageService` 请求图片时会带上：

- 默认 UA。
- `ImageRef.referer`，没有时使用站点配置的 `image_referer`。
- 当前站点保存的 Cookie。
- `ImageRef.headers` 中的自定义头（`Cookie` 会被忽略，Cookie 统一由站点 Cookie 提供）。
- 直连失败或 5xx 时回退系统代理。

图片响应会被检查：

- 必须是公网可达的 HTTP(S) URL，拒绝私有地址。
- 图片最大 30 MB。
- 按文件头识别并校验 `jpg`、`png`、`gif`、`webp`、`avif`、`heif`、`bmp`。
- 200 但内容不是图片、占位图、HTML 错误页都会失败。

### 4.2 纯本地图片解密

当 HTTP 下载到的字节不是图片时，可先用 Python 验证能否解密：

```python
import requests

from server.decrypt import build_decryptor, decrypt_bytes, detect_image_ext


DOWNLOAD_CFG = {
    "mode": "aes_cbc",
    "base64_key": "REPLACE_WITH_BASE64_KEY",
    "convert": "jpeg",
    "ext": "jpg",
}

raw = requests.get(image_url, headers={"Referer": "https://example.com/"}, timeout=20).content
decryptor = build_decryptor(DOWNLOAD_CFG, plugin=None)
plain = decrypt_bytes(raw, decryptor)
print("ext=", detect_image_ext(plain), "size=", len(plain))
assert detect_image_ext(plain) is not None
```

当前通用解密配置只支持可序列化到 `CONFIG['decrypt']` / `ImageRef.decrypt` 的方式：

- `mode="aes_cbc"`：密文前 16 字节是 IV，AES-CBC + PKCS7；密钥可写 `base64_key` 或 `key_utf8`（取 UTF-8 前 32 字节，长度必须为 16/24/32）。
- `plain_passthrough=True`：已是 JPEG/PNG/GIF/WEBP 的字节直接通过。
- `convert="jpeg"` / `ext="jpg"`：解密结果转成 JPEG；需要 Pillow 和 pycryptodome。
- 解密后必须校验图片魔数；不能只凭 `Content-Type` 或“无异常”判断成功。
- 不要使用 `site_func` 做在线阅读预览解密；预览服务没有插件实例，只支持配置式解密。

其他纯 Python 可还原的算法（字节异或、置换、base64、zlib/raw deflate、AES-ECB、AES-CBC 等）可以先用独立探测脚本验证，再决定是否扩展框架解密配置；在扩展前不要把未验证算法硬编码进插件。

---

## 5. 在本项目中实现纯 Request 插件

### 5.1 文件与类

站点插件放在 `sites_data/<简称>_crawler.py`，单文件自包含，不能 import 相邻站点的爬虫文件，兼容 Python 3.8。

类名继承 `SitePlugin`，示例：

```python
# -*- coding: utf-8 -*-
from server.models import (
    ChapterImages, ChapterRef, ComicDetail, ComicSummary,
    HomeFeed, HomeItem, HomeSection, ImageRef, PageResult,
)
from server.plugin_base import BrowseError, SitePlugin


class ExampleCrawler(SitePlugin):
    SITE_NAME = "示例漫画"
    SITE_URL = "https://example.com/"
    REQUIRES_LOGIN = False
    SUPPORTS_COOKIE_INPUT = False
    LOGIN_NOTE = "免登录可用；所有公开页面均可通过 HTTP 请求获取"
    NEEDS_BROWSER = False          # 必须为 False，表示纯 Request
    HOME_MODE = "recommendations"  # 或 "search_only"
    HEALTH_PROBE_KEYWORD = "斗破苍穹"

    CONFIG = {
        "site_id": "example",
        "site_url": SITE_URL,
        "image_attr": "data-src",
        "image_referer": "https://example.com/",
        "decrypt": None,
        "browse": {
            "home": {
                "mode": "http",
                "url": "https://example.com/",
                "sections": [
                    {
                        "id": "recommend",
                        "section_title": "推荐",
                        "layout": "grid",
                        "container": "//div[contains(@class,'comic-list')]",
                        "item": ".//a[contains(@href,'/comic/')]",
                        "title": ".//img/@alt",
                        "cover": ".//img",
                        "href": "./@href",
                        "limit": 20,
                    }
                ],
            },
            "search": {
                "mode": "http",
                "url_template": "https://example.com/search?q={keyword}&page={page}",
                "card": "//div[contains(@class,'comic-card')]",
                "title": ".//img/@alt",
                "cover": ".//img",
                "href": ".//a/@href",
                "next": "//a[@rel='next']/@href",
            },
            "detail": {
                "mode": "http",
                "url_template": "{comic_url}",
                "title": "//h1/text()",
                "cover": "//img[contains(@class,'cover')]",
                "author": "//span[contains(@class,'author')]/text()",
                "description": "//div[contains(@class,'desc')]/text()",
                "status": "//span[contains(@class,'status')]/text()",
                "tags": "//a[contains(@class,'tag')]/text()",
                "reverse_chapters": False,
                "chapters": {
                    "item": "//div[contains(@class,'chapter-list')]//a",
                    "title": "./text()",
                    "href": "./@href",
                    "locked": ".//span[contains(@class,'lock')]/text()",
                },
            },
            "images": {
                "mode": "http",
                "url_template": "{chapter_url}",
                "image_xpath": "//div[contains(@class,'reader')]//img",
                "attr": "data-src|data-original|src",
                "referer": "https://example.com/",
                "preview_supported": True,
            },
        },
    }
```

纯 Request 插件硬性规则：

- `NEEDS_BROWSER = False`。
- `CONFIG['browse']` 下所有 `mode` 都写 `"http"`。
- 不配置任何非 HTTP 的图片渲染/下载开关，图片只返回可直接 HTTP 下载的 URL 或可本地解密的数据。
- 自定义方法只调用 `ctx.fetch_html(url, mode="http")` 或普通 `requests` HTTP 请求。
- 不在插件构造函数中访问网络。
- 测试用假 `ctx`，不连接真实站点。

### 5.2 声明式配置 vs 重写方法

**普通 SSR HTML 站优先用 `CONFIG['browse']`**：

- 基类 `SitePlugin` 会自动实现首页、搜索、详情、章节图片。
- XPath 不加 `xpath:` 前缀。
- 同一字段可用 `|` 分隔多个候选 XPath。
- 首页 `section_title` 是分区标题；卡片 `title` 是单条漫画标题。
- `search.url_template` 中 `{keyword}` 会先做 `quote_plus`；`{page}` 为实际页码。
- `detail.url_template` 和 `images.url_template` 可用 `{comic_url}`、`{chapter_url}`、`{comic_ref}`、`{chapter_ref}`。
- `images.referer` 不写时默认使用章节页 URL；CDN 需要站点根 Referer 时必须显式配置。

**特殊逻辑重写方法**：

- 首页：`get_home_feed(self, page=1) -> HomeFeed`
- 搜索：`search_comics(self, keyword, page=1) -> PageResult`
- 详情：`get_comic_detail(self, comic_ref) -> ComicDetail`
- 章节图片：`get_chapter_images(self, chapter_ref) -> ChapterImages`
- 分类：`get_categories()` / `get_category_feed(category_id, page=1)`

典型场景：

- API 站直接重写详情和章节图片方法。
- 长章节列表要过滤“最新章节”或锁定章节：重写详情页解析。
- 图片列表藏在 JSON 接口：重写 `get_chapter_images`。
- 搜索无封面结果必须保留：重写 `search_comics`，不要套用要求封面的卡片过滤。

自定义方法的最小 HTTP 封装：

```python
from lxml import html


def _get_html(self, url, timeout=20):
    content = self.ctx.fetch_html(url, mode="http", timeout=timeout)
    if isinstance(content, bytes):
        content = content.decode("utf-8", errors="replace")
    return html.fromstring(content or "<html></html>")
```

POST 请求示例：

```python
import requests

from server.plugin_base import BrowseError


def _post_json(self, url, payload, referer):
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Referer": referer,
        "Origin": "https://example.com",
    }
    cookie = getattr(self.ctx, "cookie_str", None)
    if cookie:
        headers["Cookie"] = cookie

    try:
        response = requests.post(url, json=payload, headers=headers, timeout=20)
    except requests.RequestException as exc:
        raise BrowseError("HTTP_ERROR", "接口请求失败: %s" % exc) from exc

    if response.status_code != 200:
        raise BrowseError("HTTP_ERROR", "接口返回 HTTP %s" % response.status_code)

    try:
        return response.json()
    except ValueError as exc:
        raise BrowseError("PARSE_EMPTY", "接口没有返回有效 JSON") from exc
```

### 5.3 返回值字段要求

每个模型都要尽量填写 `source_urls`，至少包含来源页面/接口 URL。

- `HomeItem`：`title`、`comic_ref`、`detail_url`、`cover`/`cover_url`；有推荐章节时补 `chapter_ref`、`chapter_url`。
- `ComicSummary`：`title`、`comic_ref`、`detail_url`、`cover`/`cover_url`。
- `ChapterRef`：`chapter_ref`、`index`（1 到最后）、`title`、`url`、`locked`、`source_urls`。
- `ComicDetail`：`title`、`cover`、`detail_url`、`chapters`、`source_urls`。
- `ImageRef`：绝对 `url`、`referer`、`decrypt`（如需）、`source_urls`。
- `ChapterImages`：`images`、`total=len(images)`、`preview_supported=True`。

图片为空时不要返回“成功但无错误”的假象：抛出 `BrowseError("NO_IMAGES", ...)` 或明确返回不可预览状态及原因。

---

## 6. 验证方法

验证必须覆盖：离线解析测试、实时 HTTP 体检、真实图片字节校验、全量回归测试。任何一项失败都要如实记录。

### 6.1 第一阶段：静态检查

Python 3.8 语法兼容：

```bash
python -c "import ast,pathlib; ast.parse(pathlib.Path('sites_data/example_crawler.py').read_text(encoding='utf-8'), feature_version=(3,8))"
```

检查纯 Request 声明：

```bash
python -c "import ast,pathlib; p=pathlib.Path('sites_data/example_crawler.py'); t=p.read_text(encoding='utf-8'); assert 'NEEDS_BROWSER = False' in t; assert 'browser_render' not in t; print('pure request declaration ok')"
```

检查插件可加载及其能力：

```bash
python -c "from server.site_registry import SiteRegistry; r=SiteRegistry('sites_data'); info=r.get_info('example_crawler'); print(info)"
```

确认 `NEEDS_BROWSER=False`、纯 Request 能力正确、没有加载错误。

### 6.2 第二阶段：离线单元测试

测试文件：`tests/test_plugin_<id>.py`。测试不访问外网，用固定的 HTML/JSON 样本和假 `ctx`。

最小假上下文：

```python
from types import SimpleNamespace


def make_ctx(text):
    def fetch_html(url, mode="http", **kwargs):
        assert mode == "http"
        return text

    return SimpleNamespace(
        fetch_html=fetch_html,
        locators={},
        image_attr="src",
        cookie_str=None,
    )
```

至少覆盖以下用例：

1. 插件可加载，`SITE_NAME`、`NEEDS_BROWSER=False`、`HOME_MODE` 正确。
2. 首页：真实卡片能解析，标题/详情链接/封面绝对地址正确；广告、导航、重复项被过滤。
3. 搜索：多结果全部保留；无封面结果不被丢弃；分页字段正确；搜索不可用时抛 `NotSupportedError`。
4. 详情：标题正确；章节按阅读顺序编号 1..N；重复链接去重；“最新章节”区域没有混入；锁定章节 `locked=True`。
5. 章节目录反转：若页面从新到旧，只反转一次且重新编号。
6. 章节图片：懒加载属性取值正确；URL 全部绝对化；广告/占位图过滤；`referer` 正确；无图片时抛错或返回明确失败语义。
7. 图片解密：密文样本解密后通过 `detect_image_ext` 校验；错误密钥/坏字节应失败，不能静默返回密文。
8. 下载计划：`build_download_plan()` 输出每章 `chapter_num/title/herf_list/url`，单章内容错误被跳过而不中断全部章节。
9. 失败分支：空页面、缺字段、非 JSON、404/500 文本、超长 URL ref、非法链接都返回明确结果。

运行：

```bash
python -m pytest tests/test_plugin_example.py -q
```

测试失败时不要删除失败测试或弱化断言；修复解析代码。

### 6.3 第三阶段：直接用 Request 验证真实站点

实时体检命令：

```bash
python -m server.health --site example_crawler --json .omo/evidence/example-live.json --timeout 30
```

体检包含：

| 检查项 | 验证内容 |
|---|---|
| `home` | 首页推荐返回至少一个含标题和详情链接的卡片；`search_only` 站点会跳过并标记为仅搜索 |
| `search` | 用 `HEALTH_PROBE_KEYWORD` 搜索，必须至少有一条结果 |
| `detail` | 用首页或搜索首条漫画获取详情，必须有章节 |
| `chapters` | 章节列表非空 |
| `cover` | 首页/详情封面通过 HTTP 下载并通过图片魔数校验 |
| `image` | 首个未锁定章节的图片列表非空，且首图通过 HTTP 下载并通过图片魔数校验 |

体检状态含义：

- `available`：所有实际执行项通过；仅有首页 `search_only` 跳过也可以可用。
- `degraded`：部分检查失败；若首页失败但搜索和详情通过，会给出 `fallback=search`。
- `login_required`：失败原因指向登录/鉴权。
- `unavailable`：首页和搜索都未能完成网络探测。
- `unverified`：没有可执行检查项。

体检只能说明探测链路通过，不能替代人工核对内容完整性。

### 6.4 真实数据人工核对

对体检结果至少再人工检查：

- 首页卡片标题是否正确，不是“更新至 N 话”。
- 搜索 `HEALTH_PROBE_KEYWORD` 第一条能否进入正确详情。
- 详情章节总数与页面完整目录一致；首项是第 1 章，末项是最后一章。
- 首个未锁定章节图片数量与页面一致，前几张图片大小合理、能打开。
- 若章节为倒序展示，最终顺序已转正。
- 若存在会员/付费章节，是否全部标记 `locked=True`，没有误抓试看页。
- 站点返回无封面结果时，搜索是否仍然能显示。

### 6.5 图片与解密验证

直接下载图片做字节校验：

```python
import requests

from server.decrypt import build_decryptor, decrypt_bytes, detect_image_ext

headers = {"User-Agent": UA, "Referer": "https://example.com/"}
response = requests.get(image_url, headers=headers, timeout=20)
assert response.status_code == 200
raw = response.content
ext = detect_image_ext(raw)

if ext is None:
    decryptor = build_decryptor(
        {"mode": "aes_cbc", "base64_key": "REPLACE_ME", "ext": "jpg"},
        plugin=None,
    )
    raw = decrypt_bytes(raw, decryptor)
    ext = detect_image_ext(raw)

print("status=", response.status_code, "bytes=", len(raw), "ext=", ext)
assert ext is not None
```

图片校验失败时按以下顺序排查：

1. 返回体是不是 HTML 登录页/403 页面（检查 `Content-Type` 和响应开头）。
2. 是否缺少 `Referer` 或站点 Cookie。
3. 是否拿到的是占位图/UI 小图。
4. 图片是否加密（状态 200 但文件头不是图片魔数）。
5. 解密密钥、IV、填充或二次转换是否正确。
6. 是否被代理出口封禁：直连与系统代理分别请求对比状态码。

### 6.6 全量回归与交付验证

```bash
python -m pytest -q
```

如影响面较大，必须运行完整测试并记录数量。站点爬虫改动还要尽量用真实站点或真实接口做一次实时体检，并在结果中如实写明 `available/degraded/login_required/unavailable` 及失败项。

### 6.7 验证记录模板

交付或排查问题时，按下面格式留下证据，避免只写“测试通过”：

```markdown
## 站点验证记录

- 站点 ID：`example_crawler`
- 插件文件：`sites_data/example_crawler.py`
- 数据来源：SSR HTML / JSON API / 内联 JSON / 图片加密
- `NEEDS_BROWSER`：`False`
- 实测请求方式：GET / POST；是否需要 `Referer`：是/否；是否需要 Cookie：是/否

### 1. 静态检查
- Python 3.8 AST：通过/失败
- 插件加载：`load_error=None`；能力列表：`home/search/detail/read/download`
- 纯 Request 声明：`NEEDS_BROWSER=False`，`CONFIG['browse']` 全部为 `http` 或使用纯 HTTP 重写方法

### 2. 离线测试
- 命令：`python -m pytest tests/test_plugin_example.py -q`
- 结果：通过数量 / 总数
- 覆盖：首页、搜索、详情章节、章节图片、解密、下载计划、失败分支

### 3. 实时 Request 验证
- 首页：HTTP ___，卡片 ___ 条
- 搜索关键词：`___`；HTTP ___，结果 ___ 条，第一条标题：`___`
- 详情：HTTP ___，章节总数 ___；首章：`___`；末章：`___`；`locked` 数量：___
- 首个未锁定章节：HTTP ___，图片 ___ 张
- 图片校验：HTTP ___，`Content-Type=___`，大小 ___ 字节，图片魔数：`jpg/png/webp/...`
- 解密（如有）：算法 ___，密钥/IV 来源 ___，解密后魔数 ___
- 代理对比（如有）：直连 ___，系统代理 ___

### 4. 实时体检
- 命令：`python -m server.health --site example_crawler --json .omo/evidence/example-live.json --timeout 30`
- 状态：`available / degraded / login_required / unavailable / unverified`
- checks：`home=___ search=___ detail=___ chapters=___ cover=___ image=___`
- 失败项与原因：`___`（没有则填“无”）

### 5. 全量回归
- 命令：`python -m pytest -q`
- 结果：通过数量 / 总数
- 残余问题：`___`
```

---

## 7. 常见失败与处理表

| 现象 | 常见原因 | 纯 Request 处理 |
|---|---|---|
| 页面 403 | 代理出口 IP 被拉黑、缺 Referer/UA/Cookie | 对比直连和代理；补齐请求头；不要绕过登录/付费 |
| HTML 返回空壳，卡片全无 | 数据在接口或内联 JSON 中 | 请求页面源码，查找 `/api/`、`fetch(`、`axios`；直接请求接口 |
| 接口返回加密字符串 | 前端解密后才渲染 | 从 JS 源码提取可逆算法并在 Python 还原；无法还原则标记不支持 |
| 图片 200 但打不开 | 缺少 Referer、占位图、密文图片、内容为 HTML 错误页 | 校验文件头；补 `referer`；本地解密；校验解密结果 |
| 章节顺序错乱/多出公告 | 把“最新章节”和完整目录合并了 | 限定完整目录容器，按 URL 去重，必要时只反转一次 |
| 搜索少结果 | 过度要求封面/标题格式 | 允许无封面；标题取真实漫画名；去重按详情 URL |
| 封面/图片地址是相对路径 | 未做绝对化 | 一律 `urljoin(base_url, href)` 并只允许 HTTP(S) |
| ref 太长报错 | URL 超过 ref 长度限制 | 用原生 ID 或站内相对路径编码，保证可逆且不碰撞 |
| 登录后旧缓存仍锁章 | Cookie 变化后缓存未失效 | 插件内按登录状态清理相关缓存或调整锁定判断 |
| 站改版导致大量失败 | 选择器/接口字段变化 | 保存最新原始样本，修选择器/接口解析，补回归测试 |
| 单章屏蔽导致全部下载失败 | 异常被传播为整任务失败 | 对内容级错误抛 `BrowseError`，让下载计划跳过该章 |
| 首页解析失败但搜索可用 | 首页结构变化或没有推荐 | 返回 `search_only` 或 `degraded`，不要伪造首页卡片 |

---

## 8. 交付检查清单

- [ ] 只用 HTTP GET/POST、HTML/JSON 解析和本地 Python 解密，没有引入任何浏览器/JS 执行方案。
- [ ] 插件 `NEEDS_BROWSER = False`，浏览配置全部为 `mode="http"`。
- [ ] 首页推荐真实且可点击；无推荐则明确 `search_only`，不伪造。
- [ ] 搜索保留多条结果，允许无封面结果；搜索不可用时抛 `NotSupportedError`。
- [ ] 详情章节按阅读顺序 `1..N`，去重、标题真实、锁定标记正确。
- [ ] 章节图片全部绝对 URL，过滤占位图，Referer 与解密配置正确。
- [ ] 所有卡片/详情/章节/图片包含 `source_urls`。
- [ ] 离线单元测试通过；Python 3.8 语法检查通过；全量 `pytest` 通过。
- [ ] 实时 `python -m server.health` 已执行，JSON 证据已保存，失败项如实记录。
- [ ] 图片请求经过 `ImageService` 或独立 Request 脚本验证，文件头为真实图片魔数。
- [ ] 未提交真实 Cookie、Token、本地敏感数据。

---

## 9. 纯 Request 参考实现

本仓库中可直接参考的纯 Request 站点插件：

- `sites_data/baozimh_crawler.py`：公开接口 + 本地解码章节图。
- `sites_data/gmh_crawler.py`：公开接口 + 本地解码 + 超长 URL 紧凑 ref。
- `sites_data/haoduoman_crawler.py`：HTML 章节参数 + 本地 AES 解密。
- `sites_data/manwa1_crawler.py`：JSON API + `CONFIG['decrypt']` 图片解密。
- `sites_data/caigle_crawler.py`：SSR HTML 解析。
