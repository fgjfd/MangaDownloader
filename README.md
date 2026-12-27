# 通用漫画下载器（MangaDownloader）

一个开源、本地运行的漫画浏览与下载桌面工具，采用 **React Web 界面 + Python 本地后端 + Windows 原生窗口 / Edge 应用窗口**，支持插件化站点、在线阅读、多任务下载与每日更新检查。

- 当前版本：**v1.4.16**
- 系统要求：Windows 10 / 11
- 开源协议：MIT
- 使用说明与免责声明：[LEGAL.md](LEGAL.md)
- 联系邮箱：**3046521859@qq.com**

> 本软件只读取第三方网站公开页面，不托管、不分发漫画内容，不提供付费内容破解；仅供个人学习交流，请支持正版。

## 功能特性

- **现代 Web 界面**：暖纸色/墨色双主题，离线资源打包，无外网字体/CDN；启动时自动最大化并适配窗口缩放。
- **站点墙与健康状态**：显示站点名称、网址、Request/浏览器模式、平均加载速度、登录要求与健康状态；支持“全部 / 无需登录 / 登录 / 按响应快慢”筛选。
- **15 个站点、插件化扩展**：14 个 Request 站点 + 1 个浏览器自动化站点；每个站点是独立的 `*_crawler.py`，支持热加载。
- **首页推荐 / 搜索 / 分类**：支持站点首页推荐、站内搜索和分类列表，带本地缓存与分页去重。
- **章节选择与在线预览**：正/倒序、搜索、多选、范围选择、全选；单击选中，双击直接阅读。
- **软件内阅读器**：章节图片经本地代理（Referer/Cookie/解密/磁盘 LRU 缓存）输出，支持条漫零间隔、懒加载、预取、上下章切换和单图重试。
- **下载队列**：多任务并发、实时进度/网速/ETA、取消、失败重试、日志、打开输出目录、历史记录清理，任务持久化可恢复。
- **登录与 Cookie**：支持保存/清除站点 Cookie 与浏览器登录流程，Cookie 仅保存在本机 `cookies/`。
- **每日更新检查**：每天自动检查 `update.json`；检测到新版本时必须更新后才能继续使用，设置页“检查更新”也会显示版本信息与下载入口。
- **站点诊断**：健康检查、进度显示、上传/删除站点插件与 Cookie 管理。

## 支持站点

| 站点 | 地址 | 模式 | 需登录 | Cookie | 说明 |
|---|---|---|---|---|---|
| 包子漫画 | https://cn.bzmanga.com/classify | Request | 否 | 不需要 | 免登录浏览、搜索与下载公开章节 |
| 小包子 | https://baozimh.org/ | Request | 否 | 不需要 | 公开接口获取章节图，无需登录 |
| 哔哩哔哩漫画 | https://manga.bilibili.com/ | 浏览器 | 是 | 支持 | 付费/受限章节需登录并填写 Cookie |
| 菠萝包 | https://manhua.sfacg.com/ | Request | 是 | 支持 | 部分章节需登录；详情页受站点改版影响暂不可用 |
| 拷贝漫画 | https://www.caigle.org/category/ | Request | 否 | 不需要 | 公开章节可浏览、搜索与下载 |
| 喜漫漫画 | https://www.kutoon.com/ | Request | 是 | 支持 | 免费章节可浏览，会员专享章节需登录并填写 Cookie |
| G社漫画 | https://m.g-mh.org/ | Request | 否 | 不需要 | 公开接口获取章节图并本地解码 |
| 好多漫 | https://www.haoduoman.com/ | Request | 否 | 不需要 | 章节图片参数本地解密获取 |
| 快看漫画 | https://www.kuaikanmanhua.com/ | Request | 是 | 支持 | 付费/会员章节需登录并填写 Cookie |
| 漫蛙1–4 | https://www.manwacx.cc/ | Request | 否 | 可选 | 免登录搜索与阅读，受限内容可选填 Cookie |
| 腾讯动漫 | https://ac.qq.com/ | Request | 是 | 支持 | 付费/VIP 章节需登录并填写 Cookie |
| 漫画1234 | http://m.wmh1234.com/ | Request | 否 | 不需要 | 公开章节可浏览与下载 |

> 站点可用性取决于第三方站点与当前网络环境，可能随站点改版、地区网络或登录状态变化；部分站点可能需要代理或 VPN。

## 快速开始

### 运行源码

```bash
python -m pip install -r requirements.txt
python run_app.py
```

可选参数：`python run_app.py --host app`（强制 Edge/Chrome 应用窗口）、`--host webview`（强制 WebView2 窗口）、`--host server`（仅启动本地服务并打印 URL/Token）。

### 前端开发与测试

```bash
cd frontend
npm install
npm run build
npm run typecheck
npx vitest run
npx playwright test
```

### 打包 EXE

```powershell
powershell -ExecutionPolicy Bypass -File scripts/build_exe.ps1 -Target win10 `
  -PythonExe "C:\Users\27427\AppData\Local\Programs\Python\Python312\python.exe"
```

产物位于 `dist/`：`通用漫画下载器.exe`、`sites_data/`、`web_dist/`、`download_links.json`、`LEGAL.md`。

## 项目结构

```text
通用漫画下载器/
├── run_app.py          # 桌面应用入口
├── server/             # 本地后端 API、任务、缓存、更新检查
├── frontend/           # React + TypeScript 前端
├── sites_data/         # 15 个站点爬虫插件
├── web_dist/           # 前端构建产物
├── scripts/            # 构建与辅助脚本
├── tests/              # 后端/前端/E2E 测试与夹具
├── docs/               # 站点状态、审计、API 与爬虫开发指南（CRAWLER_GUIDE.md / PURE_REQUEST_CRAWLER_GUIDE.md）
├── LEGAL.md            # 使用说明与免责声明
├── update.json         # 更新清单（版本/日期/简短说明）
└── README.md           # 项目说明
```

## 版本与更新

- 软件每天自动检查一次 `update.json`；发现新版本后界面会被强制更新提示覆盖，下载并覆盖安装最新完整版后才能继续使用；设置页“检查更新”也会显示版本信息与下载入口。
- 下载线程上限为 3，避免并发过高触发站点限流。
- 浏览器渲染下载（图片加密站点）可在设置中选择 1–2 个独立浏览器按章节并行下载；中断或失败重试会记录页码，只跳转补下缺失页，不重新下载整章。
- 完整包与站点资源的下载链接保存在程序同级的 `download_links.json` 中，可直接修改该文件，无需重新打包；格式可参考 `download_links.example.json`。
- 覆盖安装前请退出软件，并保留 `cookies/`、`config.json`、`download_links.json`、`data/` 与漫画下载目录（默认程序目录下的「漫画」文件夹）。

## 免责声明

本软件仅作为本地浏览与下载辅助工具，不托管、不分发漫画内容，也不提供付费内容破解。请遵守当地法律法规及站点用户协议，仅用于个人学习交流，下载内容请于 24 小时内删除并支持正版。

侵权、隐私或删除请求请联系 **3046521859@qq.com**，详见 [LEGAL.md](LEGAL.md)。

## 开源协议

MIT。本项目仅供学习交流使用，请勿用于商业用途。
