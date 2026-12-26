"""Bridge catalog/session data to the existing explicit-context downloader."""
import asyncio
import inspect
import os
import tempfile
import threading
import time

from server.job_manager import JobCancelled
from server import paths
from server.models import ComicDetail
from server.plugin_support.files import safe_path_component
from server.render_options import RenderOptions
from config import BROWSER_PATHS


class DownloadRunner:
    """Run one selected-chapter download with injectable integrations."""

    def __init__(self, manager=None, session_manager=None, registry=None, catalog_store=None,
                 image_service=None, settings_provider=None, download_func=None, zip_func=None,
                 clock=None, site_crawler_provider=None, retry_http_func=None, retry_browser_func=None,
                 browser_pool=None):
        self.manager = manager
        self.session_manager = session_manager
        self.registry = registry
        self.catalog_store = catalog_store
        self.image_service = image_service
        self.settings_provider = settings_provider
        self.download_func = download_func
        self.zip_func = zip_func
        self.clock = clock
        self.site_crawler_provider = site_crawler_provider
        self.retry_http_func = retry_http_func
        self.retry_browser_func = retry_browser_func
        self.browser_pool = browser_pool

    @staticmethod
    def _await(value):
        if inspect.isawaitable(value):
            return asyncio.run(value)
        return value

    def _settings(self, job):
        value = self.settings_provider() if callable(self.settings_provider) else self.settings_provider
        result = dict(value or {})
        result.update(job.options)
        return result

    def _comic(self, job):
        data = self.catalog_store.load_comic(job.comic_ref) if self.catalog_store else None
        if data is None and self.session_manager:
            data = self.session_manager.call(job.site_id, "get_comic_detail", job.comic_ref, timeout=30)
        if isinstance(data, ComicDetail):
            return data
        if isinstance(data, dict):
            return ComicDetail.from_dict(data)
        raise ValueError("comic detail is unavailable")

    @staticmethod
    def _load_cookie_str(site_name, cookies_dir):
        try:
            target = os.path.join(cookies_dir, "%s_cookie_str.txt" % site_name)
            with open(target, "r", encoding="utf-8") as handle:
                return handle.read().strip() or None
        except OSError:
            return None

    def _plugin(self, job, settings, site_info, owned_crawlers=None):
        if self.site_crawler_provider:
            return self.site_crawler_provider(job, site_info, settings)
        if not self.registry:
            return None
        cls = self.registry.get_class(job.site_id)
        config = dict(getattr(cls, "CONFIG", {}) or {})
        site_name = str(getattr(cls, "SITE_NAME", job.site_id))
        cookies_dir = str(paths.cookies_dir(settings))
        browser_render = (bool(config.get("browser_render")) or config.get("render_mode") == "blob_hook") and bool(getattr(cls, "SITE_NAME", None))
        from server.browser_status import resolve_browser_path
        browser_path = str(resolve_browser_path(settings) or settings.get("browser_path") or BROWSER_PATHS.get(settings.get("browser_type", "edge"), BROWSER_PATHS["edge"]))
        if browser_render:
            headless = True
            if self.browser_pool is not None:
                lease = self.browser_pool.acquire(site_name, browser_path, cookies_dir)
                if owned_crawlers is not None:
                    owned_crawlers.append(lease)
                return lease.crawler.site_crawler
            from crawler import ComicCrawler
            # Browser-render downloads (e.g. Bilibili decrypted canvas/blob) always run in a background headless browser.
            crawler = ComicCrawler(site_name, browser_path, headless=headless, cookies_dir=cookies_dir)
            if owned_crawlers is not None:
                owned_crawlers.append(crawler)
            return crawler.site_crawler
        context = type("DownloadContext", (), {})()
        context.site_config = config
        context.locators = config.get("locators", {})
        context.image_attr = config.get("image_attr", "src")
        context.site_name = site_name
        context.needs_browser = bool(getattr(cls, "NEEDS_BROWSER", True))
        context.cookies_dir = cookies_dir
        context.login_mode = False
        context.page = None
        context.tab = None
        context.cookie_str = self._load_cookie_str(site_name, cookies_dir)
        return cls(context)

    def _options(self, job, settings, plugin):
        config = getattr(plugin, "CONFIG", {}) or {}
        decrypt = config.get("decrypt")
        decryptor = None
        if decrypt:
            from server.decrypt import build_decryptor
            decryptor = build_decryptor(decrypt, plugin=plugin)
        return RenderOptions(image_referer=config.get("image_referer"), decrypt=decryptor,
                             image_ext=(decrypt or {}).get("ext", "jpg"),
                             name_padding=int(settings.get("name_padding", settings.get("image_name_padding", 0))),
                             chapter_folder_naming=settings.get("chapter_folder_naming", "number"),
                             first_timeout=int(settings.get("first_timeout", 8)),
                             retry_timeout=int(settings.get("retry_timeout", 15)),
                             download_thread_count=int(settings.get("download_thread_count", settings.get("download_threads", 4))),
                             use_thread_only=(bool(settings.get("use_thread_only", False)) or
                                              str(settings.get("download_mode", "")).strip().lower() == "thread_only"),
                             create_zip=bool(settings.get("create_zip", False)))

    def _retry(self, job, manager, cancel_event, settings, plugin):
        path = (job.result or {}).get("failed_json_path")
        if not path:
            raise ValueError("failed JSON path is unavailable")
        func = self.retry_browser_func if (job.result or {}).get("render_mode") else self.retry_http_func
        if func is None:
            from downloader import download_from_failed_json
            func = download_from_failed_json
        manager.set_phase(job.id, "downloading")
        value = func(path, options=self._options(job, settings, plugin))
        result = dict(job.result or {})
        value = self._await(value)
        if isinstance(value, tuple):
            result["failed_downloads"] = value[0]
            result["failed_json_path"] = path if value[0] else None
            result["retryable"] = bool(value[0])
        manager.finish(job.id, "completed", result=result)

    def run_job(self, job, manager, cancel_event):
        """Execute one job, returning pooled browsers or closing per-job crawlers."""
        owned_crawlers = []
        failed = False
        try:
            return self._run_job_inner(job, manager, cancel_event, owned_crawlers)
        except BaseException:
            failed = True
            raise
        finally:
            for crawler in owned_crawlers:
                releaser = getattr(crawler, "release", None)
                if callable(releaser) and getattr(crawler, "_browser_lease", False):
                    try:
                        releaser(discard=failed)
                    except Exception:
                        pass
                    continue
                try:
                    page = getattr(crawler, "page", None)
                    closer = getattr(page, "quit", None) or getattr(page, "close", None)
                    if callable(closer):
                        closer()
                except Exception:
                    pass

    def _run_job_inner(self, job, manager, cancel_event, owned_crawlers=None):
        """Execute a job; cancellation is checked at every external boundary."""
        if cancel_event.is_set():
            raise JobCancelled()
        settings = self._settings(job)
        if job.dry_run:
            for phase in ("collecting", "downloading", "finalizing"):
                if cancel_event.is_set():
                    raise JobCancelled()
                manager.set_phase(job.id, phase)
                manager.append_log(job.id, "dry-run: " + phase)
            manager.finish(job.id, "completed", result={"output_dir": "", "failed_downloads": [],
                          "failed_json_path": None, "zip_path": None, "render_mode": None, "dry_run": True})
            return
        output_dir = settings.get("output_dir", settings.get("download_path", "")) or tempfile.gettempdir()
        manager.append_log(job.id, "任务参数：site_id=%s comic_ref=%s 章节数=%d 输出目录=%s" % (
            job.site_id, job.comic_ref, len(job.chapter_refs), output_dir))
        site_info = self.registry.get_info(job.site_id) if self.registry else None
        plugin = self._plugin(job, settings, site_info, owned_crawlers)
        if job.options.get("_retry"):
            self._retry(job, manager, cancel_event, settings, plugin)
            return
        manager.append_log(job.id, "读取漫画详情…")
        detail_started = time.time()
        comic = self._comic(job)
        manager.append_log(job.id, "漫画详情就绪：%s（共 %d 章，耗时 %.2fs）" % (
            getattr(comic, "title", ""), len(getattr(comic, "chapters", []) or []), time.time() - detail_started))
        selected = {ref: [] for ref in job.chapter_refs}
        for chapter in comic.chapters:
            if chapter.chapter_ref in selected:
                selected[chapter.chapter_ref] = chapter
        if any(not value for value in selected.values()):
            missing = [ref for ref, value in selected.items() if not value]
            raise ValueError("one or more chapter_refs are missing: %s" % ", ".join(str(ref)[:80] for ref in missing[:3]))
        chapters = [selected[ref] for ref in job.chapter_refs]
        chapter_dicts = [{"index": c.index, "title": c.title, "url": c.url, "chapter_ref": c.chapter_ref} for c in chapters]
        manager.update_chapters(job.id, chapter_dicts)
        plan_timeout = max(360, min(1800, 60 * max(1, len(chapters)) + 300))
        preview = "、".join("第%s章 %s" % (c.index, c.title) for c in chapters[:12])
        if len(chapters) > 12:
            preview += " 等共%d章" % len(chapters)
        manager.append_log(job.id, "开始整理下载计划：%d 章（超时上限 %d 秒）" % (len(chapters), plan_timeout))
        manager.append_log(job.id, "待解析章节：%s" % preview)

        def on_plan_progress(done=0, total=0, *_args, **_kwargs):
            try:
                done_int = int(done)
                total_int = int(total)
            except (TypeError, ValueError):
                return
            title = chapters[done_int - 1].title if 1 <= done_int <= len(chapters) else ""
            manager.append_log(job.id, "计划解析 %d/%d：%s" % (done_int, total_int or len(chapters), title))

        plan_started = time.time()
        if self.session_manager:
            data = self.session_manager.call(
                job.site_id, "build_download_plan", comic, chapters,
                progress_cb=on_plan_progress, timeout=plan_timeout)
        else:
            data = [{"chapter_num": c.index, "title": c.title, "herf_list": [], "url": c.url} for c in chapters]
        chapters_data = data if isinstance(data, list) else [data]
        manager.append_log(job.id, "下载计划完成：%d 章，耗时 %.2fs" % (len(chapters_data), time.time() - plan_started))
        planned_indices = {str(item.get("chapter_num")) for item in chapters_data
                           if isinstance(item, dict) and item.get("chapter_num") is not None}
        planned_urls = {str(item.get("url")) for item in chapters_data
                        if isinstance(item, dict) and item.get("url")}
        skipped_chapters = [
            {"index": chapter.index, "title": chapter.title, "url": chapter.url}
            for chapter in chapters
            if str(chapter.index) not in planned_indices and str(chapter.url) not in planned_urls
        ]
        if skipped_chapters:
            preview_skipped = "、".join(
                "第%s章 %s" % (item["index"], item["title"]) for item in skipped_chapters[:12]
            )
            if len(skipped_chapters) > 12:
                preview_skipped += " 等共%d章" % len(skipped_chapters)
            manager.append_log(job.id, "计划跳过 %d 章（单章无图/源站屏蔽/超时等），其余章节继续下载：%s" % (
                len(skipped_chapters), preview_skipped))
        if skipped_chapters and not chapters_data:
            raise ValueError("所选章节均无法解析（无可用图片），已跳过 %d 章" % len(skipped_chapters))
        browser_render_job = bool((getattr(plugin, "CONFIG", {}) or {}).get("browser_render"))
        total_images = 0 if browser_render_job else sum(len(item.get("herf_list", [])) for item in chapters_data)
        manager.append_log(job.id, "计划摘要：图片总数=%d 渲染模式=%s" % (
            total_images, (getattr(plugin, "CONFIG", {}) or {}).get("render_mode") or ("canvas" if browser_render_job else "http")))
        manager.update_progress(job.id, chapters_total=len(chapters_data), images_total=total_images)
        options = self._options(job, settings, plugin)
        decrypt_map = {}
        for item in chapters_data:
            if isinstance(item, dict) and isinstance(item.get("decrypt_map"), dict):
                decrypt_map.update(item["decrypt_map"])
        if decrypt_map:
            from dataclasses import replace
            options = replace(options, decrypt_map=decrypt_map)
        os.makedirs(output_dir, exist_ok=True)
        comic_folder_name = safe_path_component(job.comic_title)
        if job.cover_media_id and self.image_service:
            try:
                cover_data = self._await(self.image_service.fetch(job.cover_media_id))
                comic_dir = os.path.join(output_dir, comic_folder_name)
                os.makedirs(comic_dir, exist_ok=True)
                ext = str(cover_data[2] or "jpg").lstrip(".")
                target = os.path.join(comic_dir, "cover." + ext)
                fd, temporary = tempfile.mkstemp(prefix=".cover-", dir=comic_dir)
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(cover_data[0])
                    os.replace(temporary, target)
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
            except (OSError, RuntimeError, ValueError) as exc:
                manager.append_log(job.id, "cover skipped: " + str(exc))
        manager.set_phase(job.id, "downloading")
        manager.append_log(job.id, "开始下载：%d 章，目标目录=%s" % (
            len(chapters_data), os.path.join(output_dir, comic_folder_name)))

        state_lock = threading.Lock()
        progress_state = {"images_done": 0, "images_total": total_images, "chapters_done": 0, "log_bucket": -1}

        def progress(*args, **values):
            if cancel_event.is_set():
                raise JobCancelled()
            downloaded_bytes = 0
            if args:
                first = args[0]
                if not isinstance(first, bool) and isinstance(first, (int, float)):
                    downloaded_bytes = int(first)
                elif isinstance(first, dict):
                    downloaded_bytes = int(first.get("size") or first.get("downloaded_bytes") or 0)
            explicit_done = values.pop("images_done", None)
            explicit_total = values.pop("images_total", None)
            total_add = values.pop("images_total_add", None)
            count_image = values.pop("count_image", True)
            chapter_done = values.pop("chapters_done", None)
            values.pop("chapter_num", None)
            log_line = None
            with state_lock:
                if explicit_total is not None:
                    progress_state["images_total"] = max(0, int(explicit_total))
                if total_add is not None:
                    progress_state["images_total"] += max(0, int(total_add))
                if explicit_done is not None:
                    progress_state["images_done"] = max(0, int(explicit_done))
                elif count_image:
                    progress_state["images_done"] += 1
                if progress_state["images_total"] > 0:
                    progress_state["images_done"] = min(progress_state["images_done"], progress_state["images_total"])
                if chapter_done is not None:
                    progress_state["chapters_done"] = max(0, int(chapter_done))
                payload = dict(values)
                payload["images_done"] = progress_state["images_done"]
                payload["images_total"] = progress_state["images_total"]
                if chapter_done is not None or progress_state["chapters_done"]:
                    payload["chapters_done"] = progress_state["chapters_done"]
                total_now = progress_state["images_total"]
                done_now = progress_state["images_done"]
                if total_now > 0:
                    percent = int(done_now * 100 / total_now)
                    bucket = min(4, percent // 25)
                    if percent >= 25 and bucket > progress_state.get("log_bucket", -1):
                        progress_state["log_bucket"] = bucket
                        log_line = "下载进度：%d/%d 张（%d%%），章节 %d/%d" % (
                            done_now, total_now, percent,
                            progress_state["chapters_done"], len(chapters_data))
            manager.update_progress(job.id, downloaded_bytes=downloaded_bytes, **payload)
            if log_line:
                manager.append_log(job.id, log_line)

        # Tell downloader.py it may pass metadata kwargs (e.g. browser-discovered total pages).
        progress.accepts_meta = True

        func = self.download_func
        if func is None:
            from downloader import download_all_chapters
            func = download_all_chapters
        value = func(chapters_data, comic_folder_name, output_dir,
                     download_thread_count=options.download_thread_count, progress_callback=progress,
                     max_retries=3, use_thread_only=options.use_thread_only,
                     first_timeout=options.first_timeout, retry_timeout=options.retry_timeout,
                     site_crawler=plugin, options=options)
        failed, failed_path, should_zip = self._await(value)
        if cancel_event.is_set():
            raise JobCancelled()
        manager.append_log(job.id, "下载阶段完成：失败图片 %d 张%s" % (
            len(failed or []), ("，失败清单=" + str(failed_path)) if failed_path else ""))
        if failed:
            preview_items = []
            for item in list(failed)[:5]:
                if isinstance(item, dict):
                    preview_items.append("章节%s图%s:%s" % (
                        item.get("chapter_num", "?"), item.get("image_index", "?"),
                        str(item.get("error", ""))[:120]))
                else:
                    preview_items.append(str(item)[:120])
            manager.append_log(job.id, "失败明细（前%d条）：%s" % (
                min(5, len(failed)), " | ".join(preview_items)))
        manager.set_phase(job.id, "finalizing")
        zip_path = None
        if options.create_zip and should_zip:
            try:
                if self.zip_func:
                    zip_path = self.zip_func(comic_folder_name, output_dir)
                else:
                    from utils import zip_main_folder
                    zip_main_folder(comic_folder_name, output_dir)
                    zip_path = os.path.join(output_dir, comic_folder_name + ".zip")
            except OSError as exc:
                manager.append_log(job.id, "zip skipped: " + str(exc))
        result = {"output_dir": output_dir, "failed_downloads": failed,
                  "failed_json_path": failed_path, "zip_path": zip_path,
                  "retryable": bool(failed_path or failed),
                  "skipped_chapters": skipped_chapters,
                  "render_mode": (getattr(plugin, "CONFIG", {}) or {}).get("render_mode") or
                  ("canvas" if (getattr(plugin, "CONFIG", {}) or {}).get("browser_render") else None),
                  "dry_run": False}
        manager.update_progress(job.id, chapters_done=len(chapters_data))
        manager.append_log(job.id, "任务完成：输出目录=%s，失败图片=%d 张%s" % (
            output_dir, len(failed or []),
            ("，跳过章节=%d" % len(skipped_chapters)) if skipped_chapters else ""))
        manager.finish(job.id, "completed", result=result)
