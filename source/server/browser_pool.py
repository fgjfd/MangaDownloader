# -*- coding: utf-8 -*-
"""Warm reusable headless-browser pool for browser-render download jobs."""
import logging
import threading
import time

LOGGER = logging.getLogger(__name__)


def _close_crawler(crawler):
    if crawler is None:
        return
    try:
        close = getattr(crawler, "close", None)
        if callable(close):
            close()
            return
        page = getattr(crawler, "page", None)
        closer = getattr(page, "quit", None) or getattr(page, "close", None)
        if callable(closer):
            closer()
    except Exception:
        pass


class BrowserLease:
    """One checked-out browser; release() returns it to the pool instead of quitting."""

    _browser_lease = True

    def __init__(self, pool, key, crawler):
        self._pool = pool
        self._key = key
        self.crawler = crawler
        self._released = False
        self._release_lock = threading.Lock()

    def release(self, discard=False):
        with self._release_lock:
            if self._released:
                return
            self._released = True
        self._pool._release(self, discard=discard)


class DownloadBrowserPool:
    """Keep a bounded set of warm headless browsers for repeated downloads.

    Browsers are keyed by (site_name, browser_path, cookies_dir). Idle instances are
    reused by later jobs; failed jobs discard their browser and the next job receives
    a fresh one.
    """

    def __init__(self, factory=None, max_browsers=2, idle_ttl=1800, clock=None):
        self._factory = factory or self._default_factory
        self._max_browsers = max(1, int(max_browsers or 1))
        self._idle_ttl = max(1.0, float(idle_ttl or 1800))
        self._clock = clock or time.monotonic
        self._lock = threading.Condition()
        self._idle = []
        self._leases = 0
        self._creating = 0
        self._closed = False

    @staticmethod
    def _default_factory(site_name, browser_path, cookies_dir):
        from crawler import ComicCrawler
        return ComicCrawler(site_name, browser_path, headless=True, cookies_dir=cookies_dir)

    @staticmethod
    def _key(site_name, browser_path, cookies_dir):
        return (str(site_name), str(browser_path), str(cookies_dir))

    @staticmethod
    def _crawler_alive(crawler):
        """确认复用的浏览器会话仍可用，避免把已断开的页面交给新任务。"""
        page = getattr(crawler, "page", None)
        if page is None:
            return False
        try:
            return bool(page.run_js("return 1", timeout=3))
        except Exception:
            return False

    def _prune_expired_locked(self, now):
        expired = []
        keep = []
        for entry in self._idle:
            if now - entry["last"] > self._idle_ttl:
                expired.append(entry)
            else:
                keep.append(entry)
        self._idle = keep
        return expired

    def _total_locked(self):
        return self._leases + self._creating + len(self._idle)

    def warmup(self, site_name, browser_path, cookies_dir, count=1):
        """Launch up to ``count`` idle browsers for a site key (best effort)."""
        key = self._key(site_name, browser_path, cookies_dir)
        created = 0
        for _ in range(max(0, int(count))):
            with self._lock:
                if self._closed or self._total_locked() >= self._max_browsers:
                    break
                self._creating += 1
            crawler = None
            try:
                crawler = self._factory(*key)
            except Exception as exc:
                with self._lock:
                    self._creating -= 1
                    self._lock.notify_all()
                LOGGER.warning("后台浏览器预热失败: %s", exc)
                break
            close_now = False
            with self._lock:
                self._creating -= 1
                if self._closed:
                    close_now = True
                else:
                    self._idle.append({"key": key, "crawler": crawler, "last": self._clock()})
                    created += 1
                self._lock.notify_all()
            if close_now:
                _close_crawler(crawler)
                break
        return created

    def acquire(self, site_name, browser_path, cookies_dir, timeout=120):
        key = self._key(site_name, browser_path, cookies_dir)
        deadline = time.time() + max(0.1, float(timeout or 120))
        while True:
            with self._lock:
                if self._closed:
                    raise RuntimeError("后台浏览器池已关闭")
                expired = self._prune_expired_locked(self._clock())
                for entry in expired:
                    _close_crawler(entry["crawler"])
                for index, entry in enumerate(self._idle):
                    if entry["key"] == key:
                        self._idle.pop(index)
                        if not self._crawler_alive(entry["crawler"]):
                            # 页面已断开的浏览器直接丢弃，重新启动一个新的
                            _close_crawler(entry["crawler"])
                            continue
                        self._leases += 1
                        return BrowserLease(self, key, entry["crawler"])
                if self._total_locked() < self._max_browsers:
                    self._creating += 1
                    break
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise RuntimeError("等待后台浏览器空闲超时")
                self._lock.wait(remaining)
        try:
            crawler = self._factory(*key)
        except Exception:
            with self._lock:
                self._creating -= 1
                self._lock.notify_all()
            raise
        close_now = False
        with self._lock:
            self._creating -= 1
            if self._closed:
                close_now = True
            else:
                self._leases += 1
            self._lock.notify_all()
        if close_now:
            _close_crawler(crawler)
            raise RuntimeError("后台浏览器池已关闭")
        return BrowserLease(self, key, crawler)

    def _release(self, lease, discard=False):
        keep = False
        close_now = False
        with self._lock:
            self._leases = max(0, self._leases - 1)
            now = self._clock()
            expired = self._prune_expired_locked(now)
            crawler = lease.crawler
            if (not discard and not self._closed and getattr(crawler, "page", None) is not None
                    and len(self._idle) < self._max_browsers):
                self._idle.append({"key": lease._key, "crawler": crawler, "last": now})
                keep = True
            else:
                close_now = True
            self._lock.notify_all()
        for entry in expired:
            _close_crawler(entry["crawler"])
        if close_now and not keep:
            _close_crawler(crawler)

    def shutdown(self):
        with self._lock:
            self._closed = True
            idle = list(self._idle)
            self._idle.clear()
            self._lock.notify_all()
        for entry in idle:
            _close_crawler(entry["crawler"])
