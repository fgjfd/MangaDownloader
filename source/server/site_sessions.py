"""Thread-confined site sessions for browser and HTTP plugins.

Plugin calls are serialized per site.  ``BrowseError`` and its subclasses are
intentionally allowed through unchanged so API and health layers can inspect
their codes; session lifecycle failures use ``SiteError``.
"""
import queue
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future, TimeoutError as FutureTimeout
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from config import BROWSER_PATHS
from server import paths
from server.plugin_base import AuthRequiredError, BrowseError


class SiteError(RuntimeError):
    """An operational failure with a stable machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def __str__(self) -> str:
        return "%s: %s" % (self.code, self.message)


class _Task:
    def __init__(self, fn: Callable[..., Any], args: Tuple[Any, ...], kwargs: Dict[str, Any], future: Future) -> None:
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
        self.future = future


class PluginContext:
    """Small crawler-compatible context used by non-browser plugins."""

    def __init__(self, site_name: str, site_config: Dict[str, Any], cookies_dir: Path, http_get: Optional[Callable[..., Any]] = None) -> None:
        self.site_name = site_name
        self.site_config = site_config
        self.locators = site_config.get("locators", {})
        self.image_attr = site_config.get("image_attr", "src")
        self.cookies_dir = str(cookies_dir)
        self.cookie_str = self.load_cookie_str()
        self.login_mode = False
        self.needs_browser = False
        self.page = None
        self.tab = None
        self._http_get = http_get
        self._session = requests.Session()
        self._owner_thread = threading.current_thread()
        self._local = threading.local()

    def get_cookie_str_path(self) -> str:
        self.cookies_dir_path.mkdir(parents=True, exist_ok=True)
        return str(self.cookies_dir_path / (self.site_name + "_cookie_str.txt"))

    @property
    def cookies_dir_path(self) -> Path:
        return Path(self.cookies_dir)

    def load_cookie_str(self) -> Optional[str]:
        try:
            value = Path(self.get_cookie_str_path()).read_text(encoding="utf-8").strip()
        except OSError:
            return None
        return value or None

    def save_cookie_str(self, cookie_str: str) -> bool:
        path = Path(self.get_cookie_str_path())
        if cookie_str.strip():
            path.write_text(cookie_str.strip(), encoding="utf-8")
        elif path.exists():
            path.unlink()
        self.cookie_str = cookie_str.strip() or None
        return True

    def has_cookie_str(self) -> bool:
        return Path(self.get_cookie_str_path()).is_file()

    def clear_cookie_str(self) -> None:
        path = Path(self.get_cookie_str_path())
        if path.exists():
            path.unlink()
        self.cookie_str = None

    def has_saved_cookies(self) -> bool:
        return False

    def fetch_html(self, url: str, mode: str = "http", wait_xpath: Optional[str] = None, scroll_times: int = 0, timeout: int = 20) -> str:
        return self._fetch_http(url, timeout)

    def _fetch_http(self, url: str, timeout: int) -> str:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip, deflate",
        }
        if self.cookie_str:
            headers["Cookie"] = self.cookie_str
        kwargs = {"headers": headers, "timeout": timeout}
        proxies = None
        try:
            response = self._get(url, kwargs)
            if getattr(response, "status_code", 200) >= 500:
                raise requests.HTTPError("HTTP %s" % response.status_code)
            return _response_text(response)
        except (requests.RequestException, OSError):
            proxies = _system_proxy()
            if not proxies:
                raise
            kwargs["proxies"] = proxies
            response = self._get(url, kwargs)
            if getattr(response, "status_code", 200) >= 500:
                raise SiteError("HTTP_ERROR", "HTTP %s" % response.status_code)
            return _response_text(response)

    def _get(self, url: str, kwargs: Dict[str, Any]) -> Any:
        if self._http_get is not None:
            return self._http_get(url, **kwargs)
        if threading.current_thread() is self._owner_thread:
            return self._session.get(url, **kwargs)
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            self._local.session = session
        return session.get(url, **kwargs)


class BrowserPluginContext(PluginContext):
    """Crawler-compatible context backed by a persistent ComicCrawler."""

    def __init__(self, crawler: Any, site_config: Dict[str, Any], cookies_dir: Path) -> None:
        self.crawler = crawler
        super().__init__(crawler.site_name, site_config, cookies_dir)
        self.locators = crawler.locators
        self.image_attr = crawler.image_attr
        self.cookie_str = crawler.cookie_str
        self.login_mode = crawler.login_mode
        self.needs_browser = True
        self.page = crawler.page
        self.tab = crawler.tab

    def load_cookie_str(self) -> Optional[str]:
        return self.crawler.load_cookie_str()

    def save_cookie_str(self, cookie_str: str) -> bool:
        self.cookie_str = cookie_str.strip() or None
        return bool(self.crawler.save_cookie_str(cookie_str))

    def has_cookie_str(self) -> bool:
        return bool(self.crawler.has_cookie_str())

    def clear_cookie_str(self) -> None:
        self.crawler.clear_cookie_str()
        self.cookie_str = None

    def has_saved_cookies(self) -> bool:
        return bool(self.crawler.has_saved_cookies())

    def fetch_html(self, url: str, mode: str = "http", wait_xpath: Optional[str] = None, scroll_times: int = 0, timeout: int = 20) -> str:
        if mode != "browser":
            return self._fetch_http(url, timeout)
        self.tab.get(url)
        if wait_xpath:
            self.tab.ele(wait_xpath, timeout=timeout)
        for index in range(scroll_times):
            self.tab.run_js("window.scrollTo(0, document.body.scrollHeight * %s / %s)" % (index + 1, scroll_times + 1))
            time.sleep(0.2)
        return self.tab.html


_DISCONNECT_ERROR_NAMES = frozenset((
    "PageDisconnectedError", "PageClosedError", "BrowserConnectError",
    "TargetNotFoundError", "ContextLostError",
))


def _is_disconnect_error(exc: Optional[BaseException]) -> bool:
    """True when the browser page behind a plugin call was closed or disconnected.

    DrissionPage 的异常基类不是 RuntimeError，这里按异常类型名判断，避免强依赖浏览器库。
    """
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if type(exc).__name__ in _DISCONNECT_ERROR_NAMES:
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _response_text(response: Any) -> str:
    """Decode HTTP bodies without trusting a missing/incorrect charset header."""
    raw = getattr(response, "content", None)
    if raw is None:
        return str(getattr(response, "text", "") or "")
    if isinstance(raw, str):
        return raw
    headers = getattr(response, "headers", None) or {}
    content_type = ""
    try:
        content_type = str(headers.get("content-type") or headers.get("Content-Type") or "")
    except AttributeError:
        content_type = ""
    match = re.search(r"charset=([\w-]+)", content_type, re.IGNORECASE)
    if match:
        charset = match.group(1).lower()
        if charset in ("gb2312", "gbk"):
            charset = "gb18030"
        try:
            return raw.decode(charset, errors="replace")
        except (LookupError, UnicodeDecodeError):
            pass
    head = raw[:2048].decode("ascii", errors="ignore").lower()
    meta = re.search(r"charset=[\"\']?([\w-]+)", head)
    if meta:
        charset = meta.group(1)
        if charset in ("gb2312", "gbk"):
            charset = "gb18030"
        try:
            return raw.decode(charset, errors="replace")
        except (LookupError, UnicodeDecodeError):
            pass
    return raw.decode("utf-8", errors="replace")


def _system_proxy() -> Optional[Dict[str, str]]:
    try:
        from downloader import get_system_proxy
        value = get_system_proxy()
        return value if value else None
    except (ImportError, OSError, RuntimeError):
        return None


class SiteSession:
    """One site plugin and all of its state confined to one worker thread."""

    def __init__(self, plugin_factory: Callable[[], Any], crawler: Any = None) -> None:
        self._plugin_factory = plugin_factory
        self.crawler = crawler
        self.queue = queue.Queue()
        self.closed = False
        self.thread = threading.Thread(target=self._run, name="site-session", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        try:
            while True:
                task = self.queue.get()
                if task is None:
                    self._fail_pending()
                    return
                try:
                    if not hasattr(self, "plugin"):
                        self.plugin = self._plugin_factory()
                    result = task.fn(*task.args, **task.kwargs)
                except BaseException as exc:
                    task.future.set_exception(exc)
                else:
                    task.future.set_result(result)
        finally:
            # 浏览器只能由本线程关闭：工作线程结束（含 close 后跑完最后一个任务）时才 quit，
            # 避免关闭会话时把正在执行的页面打断成 PageDisconnectedError。
            self._close_browser()

    def _fail_pending(self) -> None:
        """Reject tasks queued behind the close sentinel instead of leaving them hanging."""
        while True:
            try:
                task = self.queue.get_nowait()
            except queue.Empty:
                return
            if task is not None:
                task.future.set_exception(SiteError("SESSION_CLOSED", "site session is closed"))

    def _close_browser(self) -> None:
        """Quit this session's browser once; safe to call repeatedly."""
        holder = getattr(self, "holder", None) or {}
        lock = holder.get("lock")
        if lock is None:
            crawler = self.crawler or holder.pop("crawler", None)
        else:
            with lock:
                crawler = self.crawler or holder.pop("crawler", None)
        _close_crawler(crawler)

    def submit(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        timeout = kwargs.pop("timeout", 30)
        if self.closed:
            raise SiteError("SESSION_CLOSED", "site session is closed")
        future = Future()
        self.queue.put(_Task(fn, args, kwargs, future))
        try:
            return future.result(timeout=timeout)
        except FutureTimeout as exc:
            raise SiteError("TIMEOUT", "site call exceeded %.3f seconds" % timeout) from exc

    def close(self, force: bool = False) -> None:
        """Stop accepting work; the worker quits its browser when its task is done.

        ``force`` quits immediately (used on shutdown, where in-flight work is lost anyway).
        """
        if self.closed:
            return
        self.closed = True
        holder = getattr(self, "holder", None) or {}
        lock = holder.get("lock")
        if lock is not None:
            with lock:
                holder["closed"] = True
        if force or not self.thread.is_alive():
            self._close_browser()
            return
        self.queue.put(None)
        if self.thread is threading.current_thread():
            return
        self.thread.join(timeout=2)


def _close_crawler(crawler: Any) -> None:
    if crawler is None:
        return
    try:
        close = getattr(crawler, "close", None)
        if callable(close):
            close()
            return
        page = getattr(crawler, "page", None)
        if page is not None and hasattr(page, "quit"):
            page.quit()
        elif page is not None and hasattr(page, "close"):
            page.close()
    except Exception:  # noqa: BROAD_EXCEPT_OK - shutdown must stay best-effort
        pass


class SiteSessionManager:
    """Manage serialized site sessions, browser LRU, cookies, and login."""

    def __init__(self, sites_dir: Optional[str] = None, registry: Any = None, settings_provider: Optional[Callable[[], Dict[str, Any]]] = None, crawler_factory: Optional[Callable[..., Any]] = None, context_factory: Optional[Callable[..., Any]] = None, clock: Optional[Callable[[], float]] = None, browser_idle_ttl: float = 600, max_browser_sessions: int = 2) -> None:
        self.registry = registry
        if self.registry is None:
            from server.site_registry import SiteRegistry
            self.registry = SiteRegistry(sites_dir=sites_dir)
        self.settings_provider = settings_provider or (lambda: {})
        self.crawler_factory = crawler_factory or self._default_crawler_factory
        self.context_factory = context_factory
        self.clock = clock or time.monotonic
        self.browser_idle_ttl = browser_idle_ttl
        self.max_browser_sessions = max_browser_sessions
        self.sessions = {}  # type: Dict[str, SiteSession]
        self.browser_lru = OrderedDict()  # type: OrderedDict[str, None]
        self.login_slots = {}  # type: Dict[str, Any]
        self.last_used = {}  # type: Dict[str, float]
        self.closed = False
        self._lock = threading.RLock()

    def _default_crawler_factory(self, *args: Any, **kwargs: Any) -> Any:
        from crawler import ComicCrawler
        return ComicCrawler(*args, **kwargs)

    def _settings(self) -> Dict[str, Any]:
        value = self.settings_provider() or {}
        return value if isinstance(value, dict) else {}

    def _paths(self) -> Tuple[str, str]:
        settings = self._settings()
        from server.browser_status import resolve_browser_path
        browser_path = resolve_browser_path(settings) or settings.get("browser_path") or BROWSER_PATHS[settings.get("browser_type", "edge")]
        cookies_dir = paths.cookies_dir(settings)
        return str(browser_path), str(cookies_dir)

    def _info_and_class(self, site_id: str) -> Tuple[Any, Any]:
        try:
            return self.registry.get_info(site_id), self.registry.get_class(site_id)
        except (KeyError, ValueError) as exc:
            raise SiteError("NOT_FOUND", "unknown site: %s" % site_id) from exc

    def _make_session(self, site_id: str) -> SiteSession:
        info, cls = self._info_and_class(site_id)
        browser_path, cookies_dir = self._paths()
        needs_browser = bool(getattr(info, "needs_browser", getattr(cls, "NEEDS_BROWSER", True)))
        config = getattr(cls, "CONFIG", {})
        holder = {"lock": threading.Lock(), "closed": False}  # type: Dict[str, Any]
        # The legacy crawler resolves plugin classes through site_discovery's
        # process-global cache; populate it once under the manager lock so
        # concurrent first sessions cannot observe a half-built cache.
        try:
            from site_discovery import discover_sites
            discover_sites()
        except Exception:  # noqa: BROAD_EXCEPT_OK - optional legacy module
            pass

        def create() -> Any:
            if needs_browser:
                crawler = self.crawler_factory(info.name, browser_path, headless=True, cookies_dir=cookies_dir)
                with holder["lock"]:
                    if holder.get("closed"):
                        _close_crawler(crawler)
                        raise SiteError("SESSION_CLOSED", "site session is closed")
                    holder["crawler"] = crawler
                context = BrowserPluginContext(crawler, config, Path(cookies_dir))
            else:
                context = PluginContext(info.name, config, Path(cookies_dir))
            if self.context_factory is not None:
                context_value = self.context_factory(site_id, context)
                context = context_value if context_value is not None else context
            holder["context"] = context
            return self.registry.create_plugin(site_id, context)

        session = SiteSession(create)
        session.needs_browser = needs_browser
        session.holder = holder
        return session

    def _ensure_session(self, site_id: str) -> SiteSession:
        with self._lock:
            if self.closed:
                raise SiteError("SESSION_CLOSED", "session manager is shut down")
            session = self.sessions.get(site_id)
            if session is None or session.closed:
                info, _ = self._info_and_class(site_id)
                session = self._make_session(site_id)
                self.sessions[site_id] = session
                if session.needs_browser:
                    self.browser_lru[site_id] = None
                    while len(self.browser_lru) > self.max_browser_sessions:
                        old_site = next(iter(self.browser_lru))
                        if old_site == site_id and len(self.browser_lru) > 1:
                            self.browser_lru.move_to_end(old_site)
                            old_site = next(iter(self.browser_lru))
                        self.browser_lru.pop(old_site, None)
                        self._close_session(old_site)
            self.last_used[site_id] = self.clock()
            if session.needs_browser:
                self.browser_lru.move_to_end(site_id)
            return session

    def call(self, site_id: str, method_name: str, *args: Any, **kwargs: Any) -> Any:
        timeout = kwargs.pop("timeout", 30)
        started = self.clock()
        try:
            return self._invoke(site_id, method_name, args, kwargs, timeout)
        except SiteError as exc:
            if exc.code != "PLUGIN_ERROR" or not _is_disconnect_error(exc.__cause__):
                raise
            if self.clock() - started > float(timeout) * 0.5:
                raise
        # 浏览器页面被并发重置/关闭导致的断连：换一个新会话重试一次，失败再如实上报
        return self._invoke(site_id, method_name, args, kwargs, timeout)

    def _invoke(self, site_id: str, method_name: str, args: Tuple[Any, ...],
                kwargs: Dict[str, Any], timeout: Any) -> Any:
        self.cleanup_idle()
        session = self._ensure_session(site_id)

        def invoke() -> Any:
            plugin = session.plugin
            method = getattr(plugin, method_name)
            return method(*args, **kwargs)

        def describe_args() -> str:
            parts = []
            for value in args:
                if isinstance(value, (str, int, float, bool)) or value is None:
                    parts.append(repr(value)[:120])
                elif isinstance(value, (list, tuple)):
                    parts.append("%s(len=%d)" % (type(value).__name__, len(value)))
                elif hasattr(value, "title"):
                    parts.append("%s(title=%s)" % (type(value).__name__, str(getattr(value, "title", ""))[:80]))
                else:
                    parts.append(type(value).__name__)
            return ", ".join(parts)

        try:
            return session.submit(invoke, timeout=timeout)
        except SiteError as exc:
            if exc.code == "TIMEOUT":
                detail = describe_args()
                self.reset(site_id)
                raise SiteError("TIMEOUT", "site call exceeded %.3f seconds (site=%s, method=%s, args=%s)" % (
                    float(timeout), site_id, method_name, detail or "none")) from exc
            raise
        except (BrowseError, AuthRequiredError):
            raise
        except Exception as exc:
            self.reset(site_id)
            raise SiteError("PLUGIN_ERROR", "site=%s method=%s: %s: %s" % (
                site_id, method_name, type(exc).__name__, exc)) from exc

    def _close_session(self, site_id: str, force: bool = False) -> None:
        session = self.sessions.pop(site_id, None)
        self.last_used.pop(site_id, None)
        self.browser_lru.pop(site_id, None)
        if session is not None:
            session.close(force=force)

    def close(self, site_id: str) -> None:
        with self._lock:
            self._close_session(site_id)

    def reset(self, site_id: str) -> None:
        self.close(site_id)

    def cleanup_idle(self) -> None:
        now = self.clock()
        with self._lock:
            for site_id, used in list(self.last_used.items()):
                if now - used > self.browser_idle_ttl:
                    self._close_session(site_id)

    def shutdown(self) -> None:
        with self._lock:
            if self.closed:
                return
            self.closed = True
            cleanup_stop = getattr(self, "_cleanup_stop", None)
            if cleanup_stop is not None:
                cleanup_stop.set()
            for site_id in list(self.sessions):
                self._close_session(site_id, force=True)
            for site_id, crawler in list(self.login_slots.items()):
                _close_crawler(crawler)
                self.login_slots.pop(site_id, None)

    def _cookie_path(self, site_id: str) -> Path:
        info, _ = self._info_and_class(site_id)
        _, cookies_dir = self._paths()
        path = Path(cookies_dir)
        path.mkdir(parents=True, exist_ok=True)
        return path / (info.name + "_cookie_str.txt")

    def save_cookie_string(self, site_id: str, cookie_str: str) -> bool:
        path = self._cookie_path(site_id)
        path.write_text(cookie_str.strip(), encoding="utf-8")
        self.reset(site_id)
        return True

    def clear_cookie_string(self, site_id: str) -> None:
        path = self._cookie_path(site_id)
        if path.exists():
            path.unlink()
        self.reset(site_id)

    def get_cookie_string(self, site_id: str) -> Optional[str]:
        """Return the saved cookie header value for server-side image fetching."""
        try:
            info, _ = self._info_and_class(site_id)
            _, cookies_dir = self._paths()
            path = Path(cookies_dir) / (info.name + "_cookie_str.txt")
            return path.read_text(encoding="utf-8").strip() or None
        except (OSError, KeyError, ValueError, SiteError):
            return None

    def get_cookie_status(self, site_id: str) -> Dict[str, bool]:
        info, cls = self._info_and_class(site_id)
        _, cookies_dir = self._paths()
        cookie_path = Path(cookies_dir) / (info.name + "_cookie_str.txt")
        browser_path = Path(cookies_dir) / (info.name + "_cookies.json")
        return {"has_browser_cookies": bool(info.needs_browser and browser_path.is_file()), "has_cookie_str": cookie_path.is_file(), "requires_login": bool(getattr(cls, "REQUIRES_LOGIN", False)), "supports_cookie": bool(getattr(info, "supports_cookie", False))}

    def start_login(self, site_id: str) -> bool:
        info, _ = self._info_and_class(site_id)
        self.close(site_id)
        if site_id in self.login_slots:
            return True
        browser_path, cookies_dir = self._paths()
        crawler = self.crawler_factory(info.name, browser_path, headless=False, login_mode=True, cookies_dir=cookies_dir)
        crawler.open_login_page()
        self.login_slots[site_id] = crawler
        return True

    def complete_login(self, site_id: str) -> bool:
        crawler = self.login_slots.get(site_id)
        if crawler is None:
            raise SiteError("SESSION_CLOSED", "no login is active")
        crawler.complete_login()
        _close_crawler(crawler)
        self.login_slots.pop(site_id, None)
        self.reset(site_id)
        return True

    def cancel_login(self, site_id: str) -> bool:
        crawler = self.login_slots.pop(site_id, None)
        if crawler is None:
            return False
        _close_crawler(crawler)
        return True

    def start_idle_cleanup(self, interval: float = 60) -> threading.Event:
        stop = threading.Event()

        def loop() -> None:
            while not stop.wait(interval):
                self.cleanup_idle()

        thread = threading.Thread(target=loop, name="site-session-cleanup", daemon=True)
        thread.start()
        self._cleanup_stop = stop
        self._cleanup_thread = thread
        return stop
