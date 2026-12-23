"""Bridge catalog/session data to the existing explicit-context downloader."""
import asyncio
import inspect
import os
import tempfile
import threading

from server.job_manager import JobCancelled
from server import paths
from server.models import ComicDetail
from server.render_options import RenderOptions
from config import BROWSER_PATHS


class DownloadRunner:
    """Run one selected-chapter download with injectable integrations."""

    def __init__(self, manager=None, session_manager=None, registry=None, catalog_store=None,
                 image_service=None, settings_provider=None, download_func=None, zip_func=None,
                 clock=None, site_crawler_provider=None, retry_http_func=None, retry_browser_func=None):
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
        browser_path = str(settings.get("browser_path") or BROWSER_PATHS.get(settings.get("browser_type", "edge"), BROWSER_PATHS["edge"]))
        if browser_render:
            from crawler import ComicCrawler
            # Browser-render downloads (e.g. Bilibili decrypted canvas/blob) always run in a background headless browser.
            headless = True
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
        return RenderOptions(image_referer=config.get("image_referer"), decrypt=decrypt,
                             image_ext=(decrypt or {}).get("ext", "jpg"),
                             name_padding=int(settings.get("name_padding", settings.get("image_name_padding", 0))),
                             chapter_folder_naming=settings.get("chapter_folder_naming", "number"),
                             first_timeout=int(settings.get("first_timeout", 8)),
                             retry_timeout=int(settings.get("retry_timeout", 15)),
                             download_thread_count=int(settings.get("download_thread_count", settings.get("download_threads", 4))),
                             use_thread_only=bool(settings.get("use_thread_only", False)),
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
        manager.finish(job.id, "completed", result=result)

    def run_job(self, job, manager, cancel_event):
        """Execute one job and always close crawlers created for that job only."""
        owned_crawlers = []
        try:
            return self._run_job_inner(job, manager, cancel_event, owned_crawlers)
        finally:
            for crawler in owned_crawlers:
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
        site_info = self.registry.get_info(job.site_id) if self.registry else None
        plugin = self._plugin(job, settings, site_info, owned_crawlers)
        if job.options.get("_retry"):
            self._retry(job, manager, cancel_event, settings, plugin)
            return
        comic = self._comic(job)
        selected = {ref: [] for ref in job.chapter_refs}
        for chapter in comic.chapters:
            if chapter.chapter_ref in selected:
                selected[chapter.chapter_ref] = chapter
        if any(not value for value in selected.values()):
            raise ValueError("one or more chapter_refs are missing")
        chapters = [selected[ref] for ref in job.chapter_refs]
        chapter_dicts = [{"index": c.index, "title": c.title, "url": c.url, "chapter_ref": c.chapter_ref} for c in chapters]
        manager.update_chapters(job.id, chapter_dicts)
        if self.session_manager:
            data = self.session_manager.call(job.site_id, "build_download_plan", comic, chapters, timeout=60)
        else:
            data = [{"chapter_num": c.index, "title": c.title, "herf_list": [], "url": c.url} for c in chapters]
        chapters_data = data if isinstance(data, list) else [data]
        browser_render_job = bool((getattr(plugin, "CONFIG", {}) or {}).get("browser_render"))
        total_images = 0 if browser_render_job else sum(len(item.get("herf_list", [])) for item in chapters_data)
        manager.update_progress(job.id, chapters_total=len(chapters_data), images_total=total_images)
        options = self._options(job, settings, plugin)
        decrypt_map = {}
        for item in chapters_data:
            if isinstance(item, dict) and isinstance(item.get("decrypt_map"), dict):
                decrypt_map.update(item["decrypt_map"])
        if decrypt_map:
            from dataclasses import replace
            options = replace(options, decrypt_map=decrypt_map)
        output_dir = settings.get("output_dir", settings.get("download_path", "")) or tempfile.gettempdir()
        os.makedirs(output_dir, exist_ok=True)
        if job.cover_media_id and self.image_service:
            try:
                cover_data = self._await(self.image_service.fetch(job.cover_media_id))
                comic_dir = os.path.join(output_dir, job.comic_title)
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

        state_lock = threading.Lock()
        progress_state = {"images_done": 0, "images_total": total_images, "chapters_done": 0}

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
                manager.update_progress(job.id, downloaded_bytes=downloaded_bytes, **payload)

        # Tell downloader.py it may pass metadata kwargs (e.g. browser-discovered total pages).
        progress.accepts_meta = True

        func = self.download_func
        if func is None:
            from downloader import download_all_chapters
            func = download_all_chapters
        value = func(chapters_data, job.comic_title, output_dir,
                     download_thread_count=options.download_thread_count, progress_callback=progress,
                     max_retries=3, use_thread_only=options.use_thread_only,
                     first_timeout=options.first_timeout, retry_timeout=options.retry_timeout,
                     site_crawler=plugin, options=options)
        failed, failed_path, should_zip = self._await(value)
        if cancel_event.is_set():
            raise JobCancelled()
        manager.set_phase(job.id, "finalizing")
        zip_path = None
        if options.create_zip and should_zip:
            try:
                if self.zip_func:
                    zip_path = self.zip_func(job.comic_title, output_dir)
                else:
                    from utils import zip_main_folder
                    zip_main_folder(job.comic_title, output_dir)
                    zip_path = os.path.join(output_dir, job.comic_title + ".zip")
            except OSError as exc:
                manager.append_log(job.id, "zip skipped: " + str(exc))
        result = {"output_dir": output_dir, "failed_downloads": failed,
                  "failed_json_path": failed_path, "zip_path": zip_path,
                  "render_mode": (getattr(plugin, "CONFIG", {}) or {}).get("render_mode") or
                  ("canvas" if (getattr(plugin, "CONFIG", {}) or {}).get("browser_render") else None),
                  "dry_run": False}
        manager.update_progress(job.id, chapters_done=len(chapters_data))
        manager.finish(job.id, "completed", result=result)
