"""Offline-friendly site availability probes and report generation."""
import argparse
import asyncio
import inspect
import json
import os
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from server import paths
from server.image_service import ImageError, ImageService
from server.models import (ChapterImages, ComicDetail, ComicSummary, HealthCheck,
                           HomeFeed, ImageRef, PageResult, SiteHealth, SiteInfo)
from server.plugin_base import AuthRequiredError


class HealthStore:
    """Atomically persist health records while preserving unrelated sites."""

    def __init__(self, path=None):
        self.path = Path(path) if path is not None else paths.health_file()
        self._lock = threading.RLock()
        self._values = self._load()

    def _load(self) -> Dict[str, SiteHealth]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            raw = raw.get("sites", raw) if isinstance(raw, dict) else {}
            return {key: SiteHealth.from_dict(value) for key, value in raw.items()
                    if isinstance(value, dict)}
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return {}

    def get(self, site_id: str) -> Optional[SiteHealth]:
        with self._lock:
            return self._values.get(site_id)

    def get_all(self) -> Dict[str, SiteHealth]:
        with self._lock:
            return dict(self._values)

    def to_dict(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            return {key: value.to_dict() for key, value in self._values.items()}

    @classmethod
    def from_dict(cls, data: Dict[str, Any], path=None):
        store = cls(path)
        store._values = {key: SiteHealth.from_dict(value) for key, value in data.items()
                         if isinstance(value, dict)}
        return store

    def update(self, value) -> SiteHealth:
        health = value if isinstance(value, SiteHealth) else SiteHealth.from_dict(value)
        with self._lock:
            self._values[health.site_id] = health
            self._save_locked()
        return health

    def remove(self, site_id: str) -> bool:
        """Delete one site's persisted health record."""
        with self._lock:
            existed = site_id in self._values
            if existed:
                del self._values[site_id]
                self._save_locked()
            return existed

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".site-health-", suffix=".tmp",
                                         dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self.to_dict(), handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, str(self.path))
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)


def _now() -> str:
    return datetime.utcnow().isoformat() + "Z"


def _value(value, model):
    return value if isinstance(value, model) else model.from_dict(value or {})


def _error_reason(exc: BaseException) -> str:
    code = getattr(exc, "code", "")
    message = getattr(exc, "message", str(exc))
    return (str(code) + ":" + str(message)).strip(":")


def _auth_error(exc: BaseException) -> bool:
    text = (_error_reason(exc)).lower()
    return (isinstance(exc, AuthRequiredError) or "auth" in text or
            "登录" in text or "login" in text or "需要登录" in text)


def _run_awaitable(value):
    if not inspect.isawaitable(value):
        return value
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(value)
    result = []
    failure = []

    def runner():
        try:
            result.append(asyncio.run(value))
        except BaseException as exc:  # noqa: BROAD_EXCEPT_OK
            failure.append(exc)

    thread = threading.Thread(target=runner)
    thread.start()
    thread.join()
    if failure:
        raise failure[0]
    return result[0]


class HealthChecker:
    """Run capability-aware probes against injected site services."""

    def __init__(self, registry, session_manager, image_service, catalog_store=None,
                 store=None, clock=None, keyword_override=None, timeout_browse=45,
                 timeout_other=30, total_budget=120):
        self.registry = registry
        self.sessions = session_manager
        self.images = image_service
        self.catalog = catalog_store
        self.store = store or HealthStore()
        self.clock = clock or time.monotonic
        self.keyword_override = keyword_override
        self.timeout_browse = timeout_browse
        self.timeout_other = timeout_other
        self.total_budget = total_budget

    def _call(self, site_id, method, *args, timeout=None):
        return _run_awaitable(self.sessions.call(site_id, method, *args,
                                                  timeout=timeout or self.timeout_other))

    def _check(self, name, action, source_urls=None):
        started = self.clock()
        try:
            value = action()
            if value is None:
                return value, self._skip(name, "unsupported")
            return value, HealthCheck(name=name, ok=True,
                                     duration_ms=int((self.clock() - started) * 1000),
                                     source_urls=source_urls or {})
        except BaseException as exc:  # noqa: BROAD_EXCEPT_OK
            reason = _error_reason(exc)
            return None, HealthCheck(name=name, reason=reason,
                                     duration_ms=int((self.clock() - started) * 1000),
                                     details={"auth": _auth_error(exc)},
                                     source_urls=source_urls or {})

    def _skip(self, name, reason, details=None):
        return HealthCheck(name=name, skipped=True, reason=reason, details=details)

    @staticmethod
    def _notify(progress_cb, site_id, step):
        if progress_cb is not None:
            try:
                progress_cb(site_id, step)
            except Exception:
                pass

    def check_site(self, site_id: str, sample_keyword: Optional[str] = None,
                   persist: bool = True, progress_cb=None) -> SiteHealth:
        started = self.clock()
        try:
            info = self.registry.get_info(site_id)
            plugin_class = self.registry.get_class(site_id)
        except KeyError as exc:
            raise ValueError("unknown site: %s" % site_id) from exc
        config = getattr(plugin_class, "CONFIG", {})
        capabilities = set(info.capabilities)
        checks = []
        candidate = None
        detail = None
        home_failed = False
        network_probe_failed = 0
        auth_seen = False
        home_mode = info.home_mode
        self._notify(progress_cb, site_id, "home")

        if "home_feed" in capabilities:
            feed, check = self._check("home", lambda: self._call(site_id, "get_home_feed",
                                                                    timeout=self.timeout_browse),
                                       {"home_url": info.url})
            if check.ok:
                feed = _value(feed, HomeFeed)
                if feed.status == "search_only":
                    check = self._skip("home", "search_only")
                    home_mode = "search_only"
                elif feed.status == "error":
                    check = HealthCheck(name="home", reason=feed.notice or "HOME_ERROR")
                    home_failed = True
                else:
                    items = [item for section in feed.sections for item in section.items
                             if item.title and (item.comic_ref or item.detail_url)]
                    if items:
                        candidate = items[0]
                    else:
                        check = HealthCheck(name="home", reason="NO_RESULT")
                        home_failed = True
            else:
                home_failed = True
                network_probe_failed += 1
                auth_seen = auth_seen or bool((check.details or {}).get("auth"))
            checks.append(check)
        else:
            checks.append(self._skip("home", "search_only"))
            home_mode = "search_only"

        self._notify(progress_cb, site_id, "search")
        if "search" in capabilities:
            keyword = sample_keyword or self.keyword_override or getattr(plugin_class, "HEALTH_PROBE_KEYWORD", "") or "斗破苍穹"
            result, check = self._check("search", lambda: self._call(site_id, "search_comics", keyword, 1),
                                        {"keyword": keyword})
            if check.ok:
                result = _value(result, PageResult)
                if result.items:
                    candidate = candidate or result.items[0]
                else:
                    check = HealthCheck(name="search", reason="NO_RESULT", details={"keyword": keyword})
            else:
                network_probe_failed += 1
                auth_seen = auth_seen or bool((check.details or {}).get("auth"))
            checks.append(check)
        else:
            checks.append(self._skip("search", "unsupported"))

        comic_ref = getattr(candidate, "comic_ref", "") or getattr(candidate, "detail_url", "")
        self._notify(progress_cb, site_id, "detail")
        if candidate is not None:
            value, check = self._check("detail", lambda: self._call(site_id, "get_comic_detail", comic_ref),
                                       {"detail_url": getattr(candidate, "detail_url", "")})
            if check.ok:
                detail = _value(value, ComicDetail)
                if not detail.chapters:
                    check = HealthCheck(name="detail", reason="NO_CHAPTERS")
            else:
                auth_seen = auth_seen or bool((check.details or {}).get("auth"))
            checks.append(check)
        else:
            checks.append(self._skip("detail", "no_candidate"))

        self._notify(progress_cb, site_id, "chapters")
        chapters = detail.chapters if detail else []
        if detail is not None and not chapters and "chapters" in capabilities:
            try:
                chapters = self._call(site_id, "list_chapters", comic_ref)
            except BaseException as exc:  # noqa: BROAD_EXCEPT_OK
                chapters = []
                auth_seen = auth_seen or _auth_error(exc)
                checks.append(HealthCheck(name="chapters", reason=_error_reason(exc),
                                          details={"auth": _auth_error(exc)}))
        if not any(item.name == "chapters" for item in checks):
            if chapters:
                checks.append(HealthCheck(name="chapters", ok=True, details={"count": len(chapters)}))
            elif detail is not None:
                checks.append(HealthCheck(name="chapters", reason="NO_CHAPTERS"))
            else:
                checks.append(self._skip("chapters", "no_detail"))

        self._notify(progress_cb, site_id, "cover")
        cover = getattr(detail, "cover", None) or getattr(candidate, "cover", None)
        if cover is None:
            cover_url = getattr(detail, "cover_url", "") or getattr(candidate, "cover_url", "")
            cover = ImageRef(url=cover_url) if cover_url else None
        if cover is not None and cover.url:
            value, check = self._check("cover", lambda: self._fetch_image(site_id, cover),
                                       {"cover_url": cover.url})
            checks.append(check)
        else:
            checks.append(self._skip("cover", "no_cover"))

        self._notify(progress_cb, site_id, "image")
        chapter = next((item for item in chapters if not item.locked), None)
        render_mode = config.get("render_mode") if isinstance(config, dict) else None
        browser_render = bool(config.get("browser_render")) if isinstance(config, dict) else False
        if chapter is None:
            checks.append(self._skip("image", "no_unlocked_chapter"))
        elif browser_render or render_mode == "blob_hook" or "reader_http" not in capabilities:
            checks.append(self._skip("image", "browser_render" if browser_render or render_mode == "blob_hook" else "reader_http_unsupported"))
        else:
            value, check = self._check("image", lambda: self._call(site_id, "get_chapter_images",
                                                                      chapter.chapter_ref),
                                       {"chapter_ref": chapter.chapter_ref})
            if check.ok:
                images = _value(value, ChapterImages)
                if images.preview_supported is False:
                    check = self._skip("image", images.reason or "preview_unsupported")
                elif not images.images:
                    check = HealthCheck(name="image", reason="NO_IMAGES")
                else:
                    try:
                        self._fetch_image(site_id, images.images[0])
                    except BaseException as exc:  # noqa: BROAD_EXCEPT_OK
                        check = HealthCheck(name="image", reason=_error_reason(exc),
                                            details={"auth": _auth_error(exc)})
            else:
                auth_seen = auth_seen or bool((check.details or {}).get("auth"))
            checks.append(check)

        executed = [item for item in checks if not item.skipped]
        passed = [item for item in executed if item.ok]
        failed = [item for item in executed if not item.ok]
        if not executed:
            status = "unverified"
        elif auth_seen or (info.requires_login and failed and all((item.details or {}).get("auth") for item in failed)):
            status = "login_required"
        elif len(passed) == len(executed):
            status = "available"
        elif home_failed and any(item.name == "search" and item.ok for item in checks) and any(item.name == "detail" and item.ok for item in checks):
            status = "degraded"
        elif network_probe_failed >= 2 and not passed:
            status = "unavailable"
        elif (network_probe_failed >= 1 and not passed and
              not any(item.name == "home" and not item.skipped for item in checks)):
            status = "unavailable"
        else:
            status = "degraded"
        fallback = "search" if status == "degraded" and home_failed else ""
        notice = ""
        if home_mode == "search_only" and status == "available":
            notice = "该站点没有首页推荐，搜索功能可用"
        elif status == "degraded":
            notice = "部分探针失败，可尝试使用搜索功能"
        elif status == "unavailable":
            notice = "首页和搜索均未能完成探测"
        health = SiteHealth(site_id=site_id, status=status, checks=checks,
                            home_mode=home_mode, fallback=fallback, checked_at=_now(),
                            duration_ms=int((self.clock() - started) * 1000), notice=notice,
                            source_urls={"site": info.url})
        if self.catalog is not None and detail is not None:
            self.catalog.save_comic(comic_ref, detail)
        if persist:
            self.store.update(health)
        return health

    def _fetch_image(self, site_id: str, image_ref: ImageRef):
        media_id = self.images.register_image(site_id, image_ref)
        public = getattr(self.images, "public_media", None)
        if callable(public):
            media_url = public(site_id, image_ref)
        else:
            media_url = self.images.resolve_media_url(site_id, image_ref)
        if media_url is None:
            return None
        try:
            data = _run_awaitable(self.images.fetch(media_id, site_id=site_id))
        except TypeError:
            data = _run_awaitable(self.images.fetch(media_id))
        if not data or not data[0]:
            raise ImageError("EMPTY_IMAGE", 422, "图片内容为空")
        return data

    def check_all(self, site_ids: Optional[Iterable[str]] = None, concurrency: int = 4) -> Dict[str, SiteHealth]:
        selected = list(site_ids) if site_ids is not None else [item.site_id for item in self.registry.get_all_infos()]
        results = {}
        with ThreadPoolExecutor(max_workers=max(1, concurrency)) as executor:
            futures = {executor.submit(self.check_site, site_id): site_id for site_id in selected}
            for future in as_completed(futures):
                site_id = futures[future]
                try:
                    results[site_id] = future.result()
                except (KeyError, ValueError) as exc:
                    results[site_id] = SiteHealth(site_id=site_id, status="unverified", notice=str(exc))
        return {key: results[key] for key in selected}


def _write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".health-report-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, str(path))
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _mark(checks, name):
    check = next((item for item in checks if item.name == name), None)
    if check is None or check.skipped:
        return "–" if check is None else "skip"
    return "✓" if check.ok else "✗"


def _markdown(results: Dict[str, SiteHealth]) -> str:
    labels = {"available": "可用", "login_required": "需登录", "degraded": "搜索降级",
              "unavailable": "不可用", "unverified": "未验证"}
    rows = ["# 站点健康报告", "", "| 站点 | ID | 状态 | 首页推荐 | 搜索 | 详情章节 | 封面 | 章节图 | 耗时ms | 检查时间 | 备注 |",
            "|---|---|---|---|---|---|---|---|---:|---|---|"]
    for site_id, health in results.items():
        rows.append("| {0} | {1} | {2} | {3} | {4} | {5} | {6} | {7} | {8} | {9} | {10} |".format(
            site_id, site_id, labels.get(health.status, health.status), _mark(health.checks, "home"),
            _mark(health.checks, "search"), _mark(health.checks, "detail"), _mark(health.checks, "cover"),
            _mark(health.checks, "image"), health.duration_ms, health.checked_at or "", health.notice))
    return "\n".join(rows) + "\n"


def _parser():
    parser = argparse.ArgumentParser(description="检查站点可用性")
    parser.add_argument("--site", action="append")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--sites-dir")
    parser.add_argument("--data-dir")
    parser.add_argument("--json", dest="json_path")
    parser.add_argument("--md", dest="md_path")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=120)
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    if not args.site and not args.all:
        args.all = True
    from server.catalog_store import CatalogStore
    from server.config_store import ConfigStore
    from server.media_cache import MediaCacheStore, MediaRegistry
    from server.site_registry import SiteRegistry
    from server.site_sessions import SiteSessionManager

    data = Path(args.data_dir).resolve() if args.data_dir else paths.data_dir()
    registry = SiteRegistry(sites_dir=args.sites_dir)
    config = ConfigStore(str(data))
    media_root = data / "cache" / "media"
    media_registry = MediaRegistry(media_root)
    image_service = ImageService(media_registry, MediaCacheStore(media_root),
                                 settings_provider=config.load)
    sessions = SiteSessionManager(sites_dir=args.sites_dir, registry=registry,
                                  settings_provider=config.load)
    checker = HealthChecker(registry, sessions, image_service,
                            catalog_store=CatalogStore(data / "cache" / "catalog"),
                            store=HealthStore(data / "site_health.json"), total_budget=args.timeout)
    try:
        results = checker.check_all(args.site, args.concurrency) if args.all else {
            site_id: checker.check_site(site_id) for site_id in args.site}
        payload = {"generated_at": _now(), "sites": [item.to_dict() for item in results.values()]}
        if args.json_path:
            _write_atomic(Path(args.json_path), json.dumps(payload, ensure_ascii=False, indent=2))
        if args.md_path:
            _write_atomic(Path(args.md_path), _markdown(results))
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    finally:
        sessions.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
