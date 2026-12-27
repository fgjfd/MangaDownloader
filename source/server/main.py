import argparse
import json
import logging
import os
import secrets
import signal
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web

from server import paths
from server.api import create_app
from server.browser_pool import DownloadBrowserPool
from server.catalog_store import CatalogStore
from server.config_store import ConfigStore
from server.download_runner import DownloadRunner
from server.events import EventHub
from server.health import HealthChecker, HealthStore
from server.image_service import ImageService
from server.job_manager import JobManager
from server.media_cache import MediaCacheStore, MediaRegistry
from server.site_registry import SiteRegistry
from server.site_sessions import SiteError, SiteSessionManager
from server.speed_store import SiteSpeedStore

LOGGER = logging.getLogger(__name__)


def build_parser():
    parser = argparse.ArgumentParser(description="通用漫画下载器 web UI")
    parser.add_argument("--host", choices=("auto", "webview", "app", "server"), default="auto")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--sites-dir", type=Path)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--fixture-media", type=Path)
    parser.add_argument("--self-test", type=Path)
    parser.add_argument("--no-idle-cleanup", action="store_true")
    return parser


class AppRuntime:
    def __init__(self, sites_dir=None, data_dir=None, fixture_media=None, port=0,
                 static_dir=None, no_idle_cleanup=False):
        self.app_dir = paths.app_dir()
        self.data_dir = paths.data_dir(data_dir)
        self.sites_dir = paths.sites_dir(sites_dir)
        self.static_dir = Path(static_dir).resolve() if static_dir is not None else paths.web_dist_dir()
        self.requested_port = int(port)
        self.fixture_media = Path(fixture_media).resolve() if fixture_media is not None else None
        self.config_store = ConfigStore(root=str(self.app_dir))
        self.registry = SiteRegistry(sites_dir=str(self.sites_dir))
        self.media_registry = MediaRegistry(cache_root=paths.media_dir(data_dir))
        self.media_cache = MediaCacheStore(cache_root=paths.media_dir(data_dir), settings_provider=self.config_store.load)
        self.catalog_store = CatalogStore(root=paths.catalog_dir(data_dir))
        self.speed_store = SiteSpeedStore(self.data_dir / "site_speeds.json")
        self.event_hub = EventHub()
        max_jobs = int(self.config_store.load().get("max_concurrent_jobs", 2) or 2)
        self.browser_pool = DownloadBrowserPool(max_browsers=8)
        self._browser_warm_started = False
        self.session_manager = SiteSessionManager(sites_dir=str(self.sites_dir), registry=self.registry,
                                                  settings_provider=self.config_store.load)
        original_cookie_status = self.session_manager.get_cookie_status

        def safe_cookie_status(site_id):
            try:
                return original_cookie_status(site_id)
            except (KeyError, SiteError):
                return {}

        self.session_manager.get_cookie_status = safe_cookie_status
        self.image_service = ImageService(
            registry=self.media_registry, cache=self.media_cache,
            config_provider=self._site_config, settings_provider=self.config_store.load,
            cookie_provider=self._cookie, url_loader=self._fixture_loader if self.fixture_media else None,
        )
        self.download_runner = DownloadRunner(session_manager=self.session_manager, registry=self.registry,
                                              catalog_store=self.catalog_store, image_service=self.image_service,
                                              settings_provider=self.config_store.load, browser_pool=self.browser_pool)
        self.job_manager = JobManager(event_hub=self.event_hub, runner=self.download_runner,
                                      max_concurrent_jobs=max_jobs,
                                      settings_provider=self.config_store.load,
                                      persist_path=self.data_dir / "jobs.json")
        self.health_store = HealthStore(path=paths.health_file(data_dir))
        self.health_checker = HealthChecker(self.registry, self.session_manager, self.image_service,
                                            catalog_store=self.catalog_store, store=self.health_store)
        self.services = SimpleNamespace(
            registry=self.registry, sites_dir=str(self.sites_dir), config_store=self.config_store,
            media_registry=self.media_registry, media_cache=self.media_cache, catalog_store=self.catalog_store,
            speed_store=self.speed_store,
            image_service=self.image_service, event_hub=self.event_hub, session_manager=self.session_manager,
            job_manager=self.job_manager, health_store=self.health_store, health_checker=self.health_checker,
            background_runner=None, data_dir=str(self.data_dir),
            health_progress_path=str(self.data_dir / "health_check_status.json"),
        )
        self.token = secrets.token_urlsafe(32)
        self.port = 0
        self.loop = self.runner = self.site = None
        self.thread = None
        self._ready = threading.Event()
        self._startup_error = None
        self._state_lock = threading.RLock()
        self._stopped = False
        self._watcher_stop = threading.Event()
        self._watcher_thread = None
        self._sites_signature = self._scan_sites_signature()

    @property
    def local_url(self):
        return "http://127.0.0.1:{}/".format(self.port)

    @property
    def url_with_token(self):
        return self.local_url + "?token=" + self.token

    def _site_config(self, site_id):
        try:
            value = dict(getattr(self.registry.get_class(site_id), "CONFIG", {}) or {})
        except KeyError:
            value = {}
        try:
            value.setdefault("name", self.registry.get_info(site_id).name)
        except KeyError:
            pass
        return value

    def _cookie(self, site_id):
        getter = getattr(self.session_manager, "get_cookie_string", None)
        if callable(getter):
            try:
                return getter(site_id)
            except (OSError, KeyError, ValueError, SiteError):
                return None
        return self.session_manager.get_cookie_status(site_id).get("cookie_str")

    def _fixture_loader(self, url, _headers, _timeout):
        prefix = "https://fixture.invalid/media/"
        if self.fixture_media is None or not url.startswith(prefix):
            raise ValueError("fixture media URL required")
        name = url[len(prefix):]
        target = (self.fixture_media / name).resolve()
        if self.fixture_media not in target.parents or not target.is_file():
            raise ValueError("fixture media file is outside the fixture directory")
        return target.read_bytes()

    @property
    def fixture_loader(self):
        return self._fixture_loader

    async def _setup(self):
        self.event_hub._loop = self.loop
        app = create_app(self.services, static_dir=str(self.static_dir), token=self.token)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, "127.0.0.1", self.requested_port)
        await self.site.start()
        sockets = getattr(getattr(self.site, "_server", None), "sockets", None) or []
        self.port = int(sockets[0].getsockname()[1]) if sockets else self.requested_port

    def _thread_main(self):
        import asyncio

        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._setup())
        except (OSError, RuntimeError, ValueError) as exc:
            self._startup_error = exc
        finally:
            self._ready.set()
        if self._startup_error is None:
            self.loop.run_forever()
        self.loop.close()

    def start(self):
        with self._state_lock:
            if self.thread is not None and self.thread.is_alive():
                return self
            self._stopped = False
            self._ready.clear()
            self._startup_error = None
            self.thread = threading.Thread(target=self._thread_main, name="comic-web-server", daemon=True)
            self.thread.start()
        if not self._ready.wait(10):
            raise RuntimeError("web server startup timed out")
        if self._startup_error is not None:
            raise RuntimeError("web server startup failed: {}".format(self._startup_error))
        if self._watcher_thread is None or not self._watcher_thread.is_alive():
            self._watcher_stop.clear()
            self._watcher_thread = threading.Thread(target=self._watch_sites, name="comic-sites-watcher", daemon=True)
            self._watcher_thread.start()
        return self

    def prewarm_browsers(self):
        """Warm headless browser instances for browser-render download sites in background."""
        if self._browser_warm_started:
            return
        self._browser_warm_started = True

        def work():
            try:
                from server.browser_status import resolve_browser
                settings = self.config_store.load()
                resolved = resolve_browser(settings)
                browser_path = resolved.get("resolved_path")
                if not browser_path:
                    return
                cookies_dir = str(paths.cookies_dir(settings))
                names = []
                for info in self.registry.get_all_infos():
                    try:
                        cls = self.registry.get_class(info.site_id)
                    except (KeyError, ValueError):
                        continue
                    config = getattr(cls, "CONFIG", {}) or {}
                    if (config.get("browser_render") or config.get("render_mode") == "blob_hook") and getattr(cls, "SITE_NAME", None):
                        names.append(str(cls.SITE_NAME))
                if not names:
                    return
                max_browsers = getattr(self.browser_pool, "_max_browsers", 2)
                max_jobs = int(settings.get("max_concurrent_jobs", 2) or 2)
                warm_target = min(2, max_browsers, max(1, max_jobs))
                for index, name in enumerate(names[:max_browsers]):
                    count = warm_target if index == 0 else 1
                    created = self.browser_pool.warmup(name, browser_path, cookies_dir, count=count)
                    warm_target -= created
                    if warm_target <= 0:
                        break
            except Exception as exc:
                LOGGER.warning("后台浏览器预热失败: %s", exc)

        threading.Thread(target=work, name="comic-browser-warm", daemon=True).start()

    def _scan_sites_signature(self):
        try:
            entries = sorted(self.sites_dir.glob("*_crawler.py"))
            return tuple((item.name, item.stat().st_mtime_ns, item.stat().st_size) for item in entries)
        except OSError:
            return ()

    def _watch_sites(self):
        """Hot-reload sites_data/*.py changes while the app is running (no restart needed)."""
        while not self._watcher_stop.wait(2.0):
            signature = self._scan_sites_signature()
            if signature == self._sites_signature:
                continue
            old_ids = [info.site_id for info in self.registry.get_all_infos()]
            try:
                self.registry.refresh()
            except (OSError, ValueError):
                continue
            new_ids = [info.site_id for info in self.registry.get_all_infos()]
            for site_id in sorted(set(old_ids + new_ids)):
                try:
                    self.session_manager.close(site_id)
                except (KeyError, SiteError, Exception):
                    pass
            self._sites_signature = signature
            try:
                self.event_hub.publish({"type": "sites.updated", "data": [info.to_dict() for info in self.registry.get_all_infos() if not getattr(info, "load_error", None)]})
            except Exception:
                pass

    async def _cleanup(self):
        if self.site is not None:
            await self.site.stop()
        if self.runner is not None:
            await self.runner.cleanup()
        self.job_manager.shutdown()
        self.session_manager.shutdown()
        self.browser_pool.shutdown()

    def stop(self):
        self._watcher_stop.set()
        with self._state_lock:
            thread = self.thread
            loop = self.loop
            if self._stopped:
                return
            if thread is None or not thread.is_alive() or loop is None or loop.is_closed():
                self._stopped = True
                self.job_manager.shutdown()
                self.session_manager.shutdown()
                self.browser_pool.shutdown()
                return
            self._stopped = True
        if threading.current_thread() is thread:
            loop.run_until_complete(self._cleanup())
            loop.stop()
        else:
            future = __import__("asyncio").run_coroutine_threadsafe(self._cleanup(), loop)
            future.result(timeout=10)
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=10)

    def serve_forever(self):
        while self.thread is not None and self.thread.is_alive():
            time.sleep(0.25)

    def health_snapshot(self):
        return self.health_store.to_dict()


def _request_json(url, token):
    request = urllib.request.Request(url, headers={"X-App-Token": token})
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


def _request_root(url, token):
    from http.cookiejar import CookieJar

    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
    with opener.open(url + "?token=" + token, timeout=5) as response:
        return response.read().decode("utf-8")


def run_self_test(output, sites_dir=None, data_dir=None, static_dir=None, host_requested="server"):
    temporary = None
    if data_dir is None:
        temporary = tempfile.TemporaryDirectory(prefix="comic-self-test-")
        data_dir = Path(temporary.name)
    runtime = AppRuntime(sites_dir=sites_dir, data_dir=data_dir, port=0, static_dir=static_dir)
    errors = []
    server_ok = False
    web_assets_ok = Path(static_dir).joinpath("index.html").is_file() if static_dir else paths.web_dist_dir().joinpath("index.html").is_file()
    sites_count = 0
    try:
        runtime.start()
        health = _request_json(runtime.local_url + "api/health", runtime.token)
        sites = _request_json(runtime.local_url + "api/sites", runtime.token)
        root = _request_root(runtime.local_url, runtime.token)
        server_ok = bool(health.get("ok") and 'id="root"' in root)
        sites_count = len(sites) if isinstance(sites, list) else 0
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        errors.append(str(exc))
    finally:
        runtime.stop()
        if temporary is not None:
            temporary.cleanup()
    result = {"ok": bool(server_ok and web_assets_ok and not errors), "host_requested": host_requested,
              "sites_count": sites_count, "web_assets_ok": web_assets_ok, "server_ok": server_ok,
              "errors": errors}
    target = Path(output)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary_file = target.with_suffix(target.suffix + ".tmp")
    temporary_file.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(temporary_file), str(target))
    return 0 if result["ok"] else 1


def main(argv=None):  # noqa: BROAD_EXCEPT_OK
    args = build_parser().parse_args(argv)
    if args.self_test:
        return run_self_test(args.self_test, args.sites_dir, args.data_dir,
                             host_requested=args.host)
    data_dir = paths.data_dir(args.data_dir)
    data_dir.joinpath("logs").mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=str(data_dir / "logs" / "app.log"), level=logging.INFO)
    runtime = AppRuntime(sites_dir=args.sites_dir, data_dir=args.data_dir,
                         fixture_media=args.fixture_media, port=args.port,
                         no_idle_cleanup=args.no_idle_cleanup)
    try:
        runtime.start()
        try:
            paths.comics_dir().mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        try:
            from crawler import kill_orphan_download_browsers
            removed = kill_orphan_download_browsers()
            if removed:
                LOGGER.info("已清理 %d 个上次遗留的调试浏览器", removed)
        except Exception:
            pass
        runtime.prewarm_browsers()
        if args.host == "server":
            print("LOCAL_URL=" + runtime.local_url, flush=True)
            print("TOKEN=" + runtime.token, flush=True)

            def stop_on_signal(_signum, _frame):
                runtime.stop()

            signal.signal(signal.SIGINT, stop_on_signal)
            signal.signal(signal.SIGTERM, stop_on_signal)
            try:
                runtime.serve_forever()
            except KeyboardInterrupt:
                pass
            return 0
        from server.window_host import run_with_host
        return run_with_host(runtime, args.host, runtime.config_store.load(), runtime.data_dir)
    except (OSError, RuntimeError, ValueError) as exc:
        LOGGER.exception("application startup failed")
        logging.getLogger(__name__).error("%s", exc)
        return 1
    finally:
        runtime.stop()


if __name__ == "__main__":
    raise SystemExit(main())
