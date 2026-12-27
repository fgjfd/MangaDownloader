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

    @staticmethod
    def _browser_target(settings, site_name):
        """浏览器渲染下载使用的（站点名, 浏览器路径, Cookie目录）"""
        from server.browser_status import resolve_browser_path
        browser_path = str(resolve_browser_path(settings) or settings.get("browser_path") or BROWSER_PATHS.get(settings.get("browser_type", "edge"), BROWSER_PATHS["edge"]))
        return str(site_name), browser_path, str(paths.cookies_dir(settings))

    def _plugin(self, job, settings, site_info, owned_crawlers=None):
        if self.site_crawler_provider:
            return self.site_crawler_provider(job, site_info, settings)
        if not self.registry:
            return None
        cls = self.registry.get_class(job.site_id)
        config = dict(getattr(cls, "CONFIG", {}) or {})
        site_name = str(getattr(cls, "SITE_NAME", job.site_id))
        browser_render = (bool(config.get("browser_render")) or config.get("render_mode") == "blob_hook") and bool(getattr(cls, "SITE_NAME", None))
        _, browser_path, cookies_dir = self._browser_target(settings, site_name)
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

    def _extra_browser_plugin(self, plugin, settings, owned_crawlers, timeout=30):
        """再取一个同站点独立浏览器用于章节分组并行；不可用时返回None"""
        if self.browser_pool is None or plugin is None:
            return None
        site_name = str(getattr(plugin, "SITE_NAME", "") or "")
        if not site_name:
            return None
        _, browser_path, cookies_dir = self._browser_target(settings, site_name)
        try:
            lease = self.browser_pool.acquire(site_name, browser_path, cookies_dir, timeout=timeout)
        except Exception:
            return None
        if owned_crawlers is not None:
            owned_crawlers.append(lease)
        return lease.crawler.site_crawler

    def _run_parallel_groups(self, func, groups, plugins, comic_folder_name, output_dir, kwargs):
        """每个浏览器处理一组章节；汇总失败列表，返回 (failed, should_zip)"""
        os.makedirs(os.path.join(output_dir, comic_folder_name), exist_ok=True)
        results = [None] * len(groups)
        errors = []
        result_lock = threading.Lock()

        def work(index):
            try:
                call_kwargs = dict(kwargs)
                call_kwargs["site_crawler"] = plugins[index]
                value = self._await(func(groups[index], comic_folder_name, output_dir, **call_kwargs))
            except BaseException as exc:
                with result_lock:
                    errors.append(exc)
                return
            with result_lock:
                results[index] = value

        threads = [threading.Thread(target=work, args=(index,), name="browser-group-%d" % index,
                                    daemon=True)
                   for index in range(len(groups))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        if errors:
            raise errors[0]
        failed = []
        should_zip = True
        for value in results:
            if not isinstance(value, tuple) or len(value) < 3:
                raise ValueError("unexpected download result")
            failed.extend(value[0] or [])
            should_zip = should_zip and bool(value[2])
        failed.sort(key=lambda item: (item.get("chapter_num", 0), item.get("image_index", 0))
                    if isinstance(item, dict) else (0, 0))
        return failed, should_zip


    def _options(self, job, settings, plugin):
        config = getattr(plugin, "CONFIG", {}) or {}
        decrypt = config.get("decrypt")
        decryptor = None
        if decrypt:
            from server.decrypt import build_decryptor
            decryptor = build_decryptor(decrypt, plugin=plugin)
        return RenderOptions(image_referer=config.get("image_referer"),
                             image_hosts=tuple(config.get("image_sources") or config.get("image_hosts") or ()),
                             decrypt=decryptor,
                             image_ext=(decrypt or {}).get("ext", "jpg"),
                             name_padding=int(settings.get("name_padding", settings.get("image_name_padding", 0))),
                             chapter_folder_naming=settings.get("chapter_folder_naming", "number"),
                             first_timeout=int(settings.get("first_timeout", 8)),
                             retry_timeout=int(settings.get("retry_timeout", 15)),
                             download_thread_count=int(settings.get("download_thread_count", settings.get("download_threads", 3))),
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

    PLAN_CHUNK_SIZE = 100
    PLAN_TIMEOUT_PER_CHAPTER = 30
    PLAN_TIMEOUT_MIN = 600
    PLAN_TIMEOUT_MAX = 3600

    @classmethod
    def _plan_timeout(cls, chapter_count):
        count = max(1, int(chapter_count or 1))
        return max(cls.PLAN_TIMEOUT_MIN, min(cls.PLAN_TIMEOUT_MAX,
                                             cls.PLAN_TIMEOUT_PER_CHAPTER * count + 300))

    @staticmethod
    def _skipped_chapters(chapters, chapters_data):
        planned_indices = {str(item.get("chapter_num")) for item in chapters_data
                           if isinstance(item, dict) and item.get("chapter_num") is not None}
        planned_urls = {str(item.get("url")) for item in chapters_data
                        if isinstance(item, dict) and item.get("url")}
        return [
            {"index": chapter.index, "title": chapter.title, "url": chapter.url}
            for chapter in chapters
            if str(chapter.index) not in planned_indices and str(chapter.url) not in planned_urls
        ]

    @staticmethod
    def _log_skipped_chapters(manager, job_id, skipped, prefix=""):
        if not skipped:
            return
        preview = "、".join("第%s章 %s" % (item["index"], item["title"]) for item in skipped[:12])
        if len(skipped) > 12:
            preview += " 等共%d章" % len(skipped)
        manager.append_log(job_id, "%s计划跳过 %d 章（单章无图/源站屏蔽/超时等），其余章节继续下载：%s" % (
            prefix, len(skipped), preview))

    SECTION_STATE_VERSION = 1

    def _new_section_state(self, job, chunks, output_dir, comic_folder_name):
        return {
            "version": self.SECTION_STATE_VERSION,
            "job_id": job.id,
            "site_id": job.site_id,
            "comic_ref": job.comic_ref,
            "comic_title": job.comic_title,
            "output_dir": output_dir,
            "comic_folder_name": comic_folder_name,
            "chunk_size": self.PLAN_CHUNK_SIZE,
            "chapter_refs": list(job.chapter_refs),
            "sections": [
                {"index": index, "chapter_refs": [c.chapter_ref for c in chunk],
                 "status": "pending", "plan": [], "skipped": [], "images_total": 0, "failed": []}
                for index, chunk in enumerate(chunks, 1)
            ],
        }

    def _load_section_state(self, manager, job, chunks, output_dir, comic_folder_name):
        state = None
        loader = getattr(manager, "load_job_state", None)
        if callable(loader):
            try:
                state = loader(job.id)
            except Exception:
                state = None
        valid = isinstance(state, dict) and state.get("version") == self.SECTION_STATE_VERSION
        if valid:
            valid = (state.get("job_id") == job.id and state.get("site_id") == job.site_id and
                     state.get("comic_ref") == job.comic_ref and state.get("output_dir") == output_dir and
                     state.get("comic_folder_name") == comic_folder_name and
                     state.get("chunk_size") == self.PLAN_CHUNK_SIZE and
                     state.get("chapter_refs") == list(job.chapter_refs))
        if valid:
            sections = state.get("sections")
            if not isinstance(sections, list) or len(sections) != len(chunks):
                valid = False
            else:
                for section, chunk in zip(sections, chunks):
                    if not isinstance(section, dict) or section.get("chapter_refs") != [c.chapter_ref for c in chunk]:
                        valid = False
                        break
        if not valid:
            return self._new_section_state(job, chunks, output_dir, comic_folder_name), False
        for section in state["sections"]:
            plan = section.get("plan") if isinstance(section.get("plan"), list) else []
            skipped = section.get("skipped") if isinstance(section.get("skipped"), list) else []
            failed = section.get("failed") if isinstance(section.get("failed"), list) else []
            section["plan"] = plan
            section["skipped"] = skipped
            section["failed"] = failed
            try:
                section["images_total"] = max(0, int(section.get("images_total") or 0))
            except (TypeError, ValueError):
                section["images_total"] = 0
            status = str(section.get("status") or "pending")
            if status == "completed" and failed:
                status = "failed"
            elif status == "completed" and not plan:
                status = "skipped"
            elif status == "skipped" and plan:
                status = "planned"
            elif status in ("planned", "failed") and not plan:
                status = "pending"
            elif status not in ("pending", "planned", "completed", "failed", "skipped"):
                status = "pending"
            section["status"] = status
        return state, True

    @staticmethod
    def _save_section_state(manager, job_id, state):
        saver = getattr(manager, "save_job_state", None)
        if callable(saver):
            try:
                saver(job_id, state)
            except Exception:
                pass

    @staticmethod
    def _state_totals(state):
        total_images = 0
        completed_images = 0
        completed_chapters = 0
        all_plan = []
        all_skipped = []
        all_failed = []
        for section in state.get("sections", []):
            plan = section.get("plan") or []
            all_plan.extend(plan)
            all_skipped.extend(section.get("skipped") or [])
            all_failed.extend(section.get("failed") or [])
            images = int(section.get("images_total") or 0)
            total_images += images
            if section.get("status") == "completed":
                completed_images += images
            if section.get("status") in ("completed", "skipped"):
                completed_chapters += len(section.get("chapter_refs") or [])
        return {
            "total_images": total_images,
            "completed_images": completed_images,
            "completed_chapters": completed_chapters,
            "plan": all_plan,
            "skipped": all_skipped,
            "failed": all_failed,
        }

    def run_job(self, job, manager, cancel_event):
        """Execute one job, returning pooled browsers or closing per-job crawlers."""
        owned_crawlers = []
        failed = False
        try:
            result = self._run_job_inner(job, manager, cancel_event, owned_crawlers)
            current = manager.get(job.id) if manager is not None else None
            job_result = getattr(current, "result", None) or {}
            if isinstance(job_result, dict) and job_result.get("failed_downloads"):
                # 有失败图片说明浏览器可能已异常（如页面断开），不要把它放回空闲池复用
                failed = True
            return result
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
                    close = getattr(crawler, "close", None)
                    if callable(close):
                        close()
                        continue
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
        output_dir = settings.get("output_dir", settings.get("download_path", "")) or str(paths.comics_dir())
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
        chunks = [chapters[i:i + self.PLAN_CHUNK_SIZE]
                  for i in range(0, len(chapters), self.PLAN_CHUNK_SIZE)]
        multi_section = len(chunks) > 1
        preview = "、".join("第%s章 %s" % (c.index, c.title) for c in chapters[:12])
        if len(chapters) > 12:
            preview += " 等共%d章" % len(chapters)
        if multi_section:
            manager.append_log(job.id, "章节较多（%d 章），按每 %d 章分 %d 节下载" % (
                len(chapters), self.PLAN_CHUNK_SIZE, len(chunks)))
            manager.append_log(job.id, "开始分节处理：%d 章，共 %d 节（每节最多 %d 章）" % (
                len(chapters), len(chunks), self.PLAN_CHUNK_SIZE))
        else:
            manager.append_log(job.id, "开始整理下载计划：%d 章（超时上限 %d 秒）" % (
                len(chapters), self._plan_timeout(len(chapters))))
        manager.append_log(job.id, "待解析章节：%s" % preview)

        os.makedirs(output_dir, exist_ok=True)
        comic_folder_name = safe_path_component(job.comic_title)
        comic_dir = os.path.join(output_dir, comic_folder_name)
        browser_render_job = bool((getattr(plugin, "CONFIG", {}) or {}).get("browser_render"))
        render_mode = (getattr(plugin, "CONFIG", {}) or {}).get("render_mode") or (
            "canvas" if browser_render_job else None)
        # 浏览器渲染站点可用 2 个独立浏览器按章节拆分并行（同一浏览器多标签会因
        # 后台标签rAF节流卡死，只有独立浏览器进程才能真正并行）
        parallel_browsers = 1
        if browser_render_job:
            try:
                parallel_browsers = int(settings.get("browser_parallel_downloads", 1) or 1)
            except (TypeError, ValueError):
                parallel_browsers = 1
            parallel_browsers = max(1, min(2, parallel_browsers))
        extra_plugin = None
        state, resumed = self._load_section_state(manager, job, chunks, output_dir, comic_folder_name)
        self._save_section_state(manager, job.id, state)
        totals = self._state_totals(state)
        if resumed:
            manager.append_log(job.id, "检测到断点：已完成 %d/%d 节，继续未完成章节" % (
                sum(1 for section in state["sections"] if section.get("status") in ("completed", "skipped")),
                len(state["sections"])))
        options = self._options(job, settings, plugin)
        if totals["plan"]:
            from downloader import save_image_urls_to_json
            os.makedirs(comic_dir, exist_ok=True)
            save_image_urls_to_json(totals["plan"], comic_folder_name, output_dir, options)
        if job.cover_media_id and self.image_service:
            try:
                cover_data = self._await(self.image_service.fetch(job.cover_media_id))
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
        manager.append_log(job.id, "开始下载：%d 章，目标目录=%s" % (len(chapters), comic_dir))

        state_lock = threading.Lock()
        progress_state = {"images_done": totals["completed_images"],
                          "images_total": totals["total_images"],
                          "chapters_done": totals["completed_chapters"], "log_bucket": -1,
                          "chapter_pages_done": 0, "chapter_pages_total": 0}
        manager.update_progress(job.id, chapters_total=len(chapters),
                                images_total=totals["total_images"],
                                images_done=totals["completed_images"],
                                chapters_done=totals["completed_chapters"])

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
            done_add = values.pop("images_done_add", None)
            explicit_total = values.pop("images_total", None)
            total_add = values.pop("images_total_add", None)
            count_image = values.pop("count_image", True)
            log_text = values.pop("log_text", None)
            page_done = values.pop("chapter_pages_done", None)
            page_total = values.pop("chapter_pages_total", None)
            chapter_done = values.pop("chapters_done", None)
            chapter_step = values.pop("chapter_step", False)
            values.pop("chapter_num", None)
            if browser_render_job:
                # 浏览器渲染站点的总页数只有逐章打开才知道，累加进“总图片数”会让
                # 进度条长期停在 90%~100%；这里只累计已处理张数，百分比按章节走
                explicit_total = None
                total_add = None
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
                if done_add is not None:
                    # 逐张增量计数（浏览器渲染站点在渲染/捕获每页时立即上报）
                    progress_state["images_done"] = max(0, progress_state["images_done"] + int(done_add))
                if progress_state["images_total"] > 0:
                    progress_state["images_done"] = min(progress_state["images_done"], progress_state["images_total"])
                if chapter_done is not None:
                    progress_state["chapters_done"] = max(0, int(chapter_done))
                if page_done is not None:
                    progress_state["chapter_pages_done"] = max(0, int(page_done))
                if page_total is not None:
                    progress_state["chapter_pages_total"] = max(0, int(page_total))
                if chapter_step:
                    progress_state["chapters_done"] = min(len(chapters), progress_state["chapters_done"] + 1)
                    # 章节完成后清空当前章节页进度，避免百分比多算一章
                    progress_state["chapter_pages_done"] = 0
                    progress_state["chapter_pages_total"] = 0
                payload = dict(values)
                payload["images_done"] = progress_state["images_done"]
                payload["images_total"] = progress_state["images_total"]
                if browser_render_job:
                    payload["chapter_pages_done"] = progress_state["chapter_pages_done"]
                    payload["chapter_pages_total"] = progress_state["chapter_pages_total"]
                if chapter_done is not None or chapter_step or progress_state["chapters_done"]:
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
                            progress_state["chapters_done"], len(chapters))
            manager.update_progress(job.id, downloaded_bytes=downloaded_bytes, **payload)
            if log_text:
                manager.append_log(job.id, str(log_text))
            if log_line:
                manager.append_log(job.id, log_line)

        # Tell downloader.py it may pass metadata kwargs (e.g. browser-discovered total pages).
        progress.accepts_meta = True

        func = self.download_func
        if func is None:
            from downloader import download_all_chapters
            func = download_all_chapters
        decrypt_map = {}
        processed_chapters = totals["completed_chapters"]
        sections_should_zip = True
        for section_index, chunk in enumerate(chunks, 1):
            section = state["sections"][section_index - 1]
            section_label = "第%d/%d节 " % (section_index, len(chunks)) if multi_section else ""
            if section.get("status") in ("completed", "skipped"):
                if resumed:
                    manager.append_log(job.id, "%s已完成，跳过（断点续传）" % section_label)
                continue

            if not section.get("plan"):
                chunk_timeout = self._plan_timeout(len(chunk))
                if multi_section:
                    manager.append_log(job.id, "%s开始整理下载计划：%d 章（第%s章-第%s章，超时上限 %d 秒）" % (
                        section_label, len(chunk), chunk[0].index, chunk[-1].index, chunk_timeout))
                else:
                    manager.append_log(job.id, "开始整理下载计划：%d 章（超时上限 %d 秒）" % (
                        len(chunk), chunk_timeout))

                def on_plan_progress(done=0, total=0, *_args, _chunk=chunk, _label=section_label, **_kwargs):
                    try:
                        done_int = int(done)
                        total_int = int(total)
                    except (TypeError, ValueError):
                        return
                    title = _chunk[done_int - 1].title if 1 <= done_int <= len(_chunk) else ""
                    manager.append_log(job.id, "%s计划解析 %d/%d：%s" % (
                        _label, done_int, total_int or len(_chunk), title))

                section_started = time.time()
                try:
                    if self.session_manager:
                        data = self.session_manager.call(
                            job.site_id, "build_download_plan", comic, chunk,
                            progress_cb=on_plan_progress, timeout=chunk_timeout)
                    else:
                        data = [{"chapter_num": c.index, "title": c.title, "herf_list": [], "url": c.url} for c in chunk]
                except BaseException:
                    section["status"] = "pending"
                    self._save_section_state(manager, job.id, state)
                    raise
                chunk_data = data if isinstance(data, list) else [data]
                chunk_skipped = self._skipped_chapters(chunk, chunk_data)
                section["plan"] = chunk_data
                section["skipped"] = chunk_skipped
                section["images_total"] = 0 if browser_render_job else sum(
                    len(item.get("herf_list", [])) for item in chunk_data)
                section["failed"] = []
                section["status"] = "planned" if chunk_data else "skipped"
                self._save_section_state(manager, job.id, state)
                self._log_skipped_chapters(manager, job.id, chunk_skipped, prefix=section_label)
                if multi_section:
                    manager.append_log(job.id, "%s计划完成：%d 章，耗时 %.2fs" % (
                        section_label, len(chunk_data), time.time() - section_started))
                else:
                    manager.append_log(job.id, "下载计划完成：%d 章，耗时 %.2fs" % (
                        len(chunk_data), time.time() - section_started))
                planned = [item for current in state["sections"] for item in (current.get("plan") or [])]
                if planned:
                    from downloader import save_image_urls_to_json
                    os.makedirs(comic_dir, exist_ok=True)
                    save_image_urls_to_json(planned, comic_folder_name, output_dir, options)
                totals = self._state_totals(state)
                with state_lock:
                    progress_state["images_total"] = totals["total_images"]
                manager.update_progress(job.id, images_total=totals["total_images"])
            else:
                if multi_section:
                    manager.append_log(job.id, "%s复用已保存计划：%d 章" % (section_label, len(section["plan"])))
                if not section.get("images_total") and section.get("plan"):
                    section["images_total"] = 0 if browser_render_job else sum(
                        len(item.get("herf_list", [])) for item in section["plan"])
                    self._save_section_state(manager, job.id, state)
                totals = self._state_totals(state)
                with state_lock:
                    progress_state["images_total"] = totals["total_images"]
                manager.update_progress(job.id, images_total=totals["total_images"])

            if section.get("status") == "skipped" or not section.get("plan"):
                section["status"] = "skipped"
                self._save_section_state(manager, job.id, state)
                processed_chapters += len(chunk)
                with state_lock:
                    progress_state["chapters_done"] = min(len(chapters), processed_chapters)
                manager.update_progress(job.id, chapters_done=min(len(chapters), processed_chapters))
                continue

            if multi_section:
                manager.append_log(job.id, "%s开始下载：%d 章" % (section_label, len(section["plan"])))
            for item in section["plan"]:
                if isinstance(item, dict) and isinstance(item.get("decrypt_map"), dict):
                    decrypt_map.update(item["decrypt_map"])
            section_options = options
            if decrypt_map:
                from dataclasses import replace
                section_options = replace(options, decrypt_map=decrypt_map)
            download_kwargs = dict(
                download_thread_count=section_options.download_thread_count, progress_callback=progress,
                max_retries=3, use_thread_only=section_options.use_thread_only,
                first_timeout=section_options.first_timeout, retry_timeout=section_options.retry_timeout,
                site_crawler=plugin, options=section_options,
                write_manifest=False, write_failed_json=False)
            groups = [section["plan"]]
            plugins = [plugin]
            if parallel_browsers > 1 and len(section["plan"]) > 1:
                if extra_plugin is None:
                    extra_plugin = self._extra_browser_plugin(plugin, settings, owned_crawlers)
                    manager.append_log(job.id, "启用双浏览器并行下载：章节交替分给 2 个浏览器"
                                       if extra_plugin is not None else
                                       "第二个浏览器暂不可用，改为单浏览器顺序下载")
                if extra_plugin is not None:
                    # 交替分章：各浏览器负载更均衡，章节目录互相独立不会乱序
                    groups = [section["plan"][index::2] for index in range(2)]
                    plugins = [plugin, extra_plugin]
            try:
                if len(groups) > 1:
                    section_failed, section_should_zip = self._run_parallel_groups(
                        func, groups, plugins, comic_folder_name, output_dir, download_kwargs)
                else:
                    value = func(groups[0], comic_folder_name, output_dir, **download_kwargs)
                    section_failed, _, section_should_zip = self._await(value)
            except JobCancelled:
                section["status"] = "planned"
                self._save_section_state(manager, job.id, state)
                raise
            except BaseException:
                section["status"] = "failed"
                self._save_section_state(manager, job.id, state)
                raise
            if cancel_event.is_set():
                section["status"] = "planned"
                self._save_section_state(manager, job.id, state)
                raise JobCancelled()
            section["failed"] = list(section_failed or [])
            section["status"] = "completed" if not section["failed"] else "failed"
            sections_should_zip = sections_should_zip and bool(section_should_zip)
            self._save_section_state(manager, job.id, state)
            processed_chapters += len(chunk)
            with state_lock:
                progress_state["chapters_done"] = min(len(chapters), processed_chapters)
            manager.update_progress(job.id, chapters_done=min(len(chapters), processed_chapters))
            if multi_section:
                manager.append_log(job.id, "%s下载完成：失败图片 %d 张" % (
                    section_label, len(section["failed"])))

        totals = self._state_totals(state)
        chapters_data = totals["plan"]
        skipped_chapters = totals["skipped"]
        failed = totals["failed"]
        if skipped_chapters and not chapters_data:
            deleter = getattr(manager, "delete_job_state", None)
            if callable(deleter):
                deleter(job.id)
            raise ValueError("所选章节均无法解析（无可用图片），已跳过 %d 章" % len(skipped_chapters))
        should_zip = sections_should_zip and all(section.get("status") in ("completed", "skipped")
                                                 for section in state["sections"]) and not failed
        failed_path = None
        if failed:
            from downloader import save_failed_json
            site_name = getattr(plugin, "SITE_NAME", None) if plugin else None
            failed_path = save_failed_json(failed, comic_folder_name, output_dir,
                                           site_name=site_name, render_mode=render_mode)
            should_zip = False
        else:
            for name in ("image_urls.json", "failed_images.json"):
                path = os.path.join(comic_dir, name)
                if os.path.exists(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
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
                  "render_mode": render_mode,
                  "dry_run": False}
        manager.update_progress(job.id, chapters_done=len(chapters))
        manager.append_log(job.id, "任务完成：输出目录=%s，失败图片=%d 张%s" % (
            output_dir, len(failed or []),
            ("，跳过章节=%d" % len(skipped_chapters)) if skipped_chapters else ""))
        manager.finish(job.id, "completed", result=result)
