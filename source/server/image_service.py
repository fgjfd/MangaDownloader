"""Safe image proxying, validation, decryption, and cache coordination."""
import asyncio
import ipaddress
import os
import re
import socket
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple, Union
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests
from requests.adapters import HTTPAdapter

from server.decrypt import build_decryptor, decrypt_bytes, detect_image_ext, is_image_magic
from server.media_cache import CONTENT_TYPES, MediaCacheStore, MediaRegistry, content_type_for_ext
from server.models import ImageRef
from server.paths import cookies_dir

Loader = Callable[[str, Dict[str, str], int], bytes]
PRIVATE_HOST_RE = re.compile(
    r"^(localhost|127\.|10\.|192\.168\.|169\.254\.|0\.0\.0\.0$|::1$|.*\.local$|"
    r"172\.(?:1[6-9]|2\d|3[01])\.|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.)",
    re.IGNORECASE,
)
_BLOCKED_NETWORKS = tuple(ipaddress.ip_network(value) for value in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
    "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.168.0.0/16", "198.18.0.0/15",
    "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4", "255.255.255.255/32",
    "::/128", "::1/128", "fc00::/7", "fe80::/10", "ff00::/8", "2001:db8::/32",
))
_MAX_REDIRECTS = 5


def _is_blocked_address(address) -> bool:
    if address.is_private or address.is_loopback or address.is_link_local or address.is_unspecified or address.is_reserved or address.is_multicast:
        return True
    return any(address.version == network.version and address in network for network in _BLOCKED_NETWORKS)


def _assert_public_resolution(host: str) -> None:
    """Reject hostnames resolving to loopback/private/link-local addresses.

    DNS failures are ignored here so the actual request can report its normal
    upstream error; a successful resolution containing any blocked address is
    rejected before the socket is opened.
    """
    host = str(host or "").strip().strip("[]").split("%", 1)[0]
    if not host:
        raise ImageError("UNSAFE_URL", 422, "图片地址缺少主机名")
    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, OSError, UnicodeError):
        return
    for info in infos:
        try:
            raw = info[4][0]
        except (IndexError, TypeError):
            continue
        try:
            address = ipaddress.ip_address(str(raw).split("%", 1)[0])
        except ValueError:
            continue
        if _is_blocked_address(address):
            raise ImageError("UNSAFE_URL", 422, "图片地址解析到本地或私有主机")


class ImageError(RuntimeError):
    """Structured error returned by image service boundaries."""

    def __init__(self, code: str, http_status: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.message = message


def _safe_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise ImageError("UNSAFE_URL", 400, "仅允许带主机的 HTTP(S) 图片地址")
    host = parts.hostname.lower().rstrip(".")
    if PRIVATE_HOST_RE.match(host):
        raise ImageError("UNSAFE_URL", 422, "图片地址指向本地或私有主机")
    try:
        address = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        address = None
    if address is not None and _is_blocked_address(address):
        raise ImageError("UNSAFE_URL", 422, "图片地址指向本地或私有主机")
    netloc = host
    if parts.port is not None:
        netloc += ":" + str(parts.port)
    return urlunsplit((parts.scheme.lower(), netloc, parts.path, parts.query, parts.fragment))


def ensure_public_url(url: str) -> str:
    """Validate a public HTTP(S) URL, including DNS resolution when available."""
    safe = _safe_url(url)
    _assert_public_resolution(urlsplit(safe).hostname or "")
    return safe


class ImageService:
    """Serve registered HTTP images without exposing arbitrary URL proxying."""

    def __init__(self, registry: MediaRegistry, cache: MediaCacheStore, config_provider=None, url_loader: Optional[Loader] = None, settings_provider=None, cookie_provider=None) -> None:
        self.registry = registry
        self.cache = cache
        self.config_provider = config_provider
        self.url_loader = url_loader
        self.settings_provider = settings_provider
        self.cookie_provider = cookie_provider
        self._locks = {}
        self._locks_guard = threading.Lock()
        self._semaphore = None
        self._semaphore_limit = None
        self._local = threading.local()
        self._last_enforce_time = 0.0
        self._enforce_lock = threading.Lock()
        self._enforce_interval = 30.0

    def register_image(self, site_id: str, image_ref: Union[ImageRef, Dict[str, object]]) -> str:
        """Validate an HTTP reference when applicable, then register it."""
        ref = image_ref if isinstance(image_ref, ImageRef) else ImageRef.from_dict(image_ref)
        if ref.kind == "http":
            ref = ImageRef(url=_safe_url(ref.url), referer=ref.referer, kind=ref.kind, decrypt=ref.decrypt, headers=ref.headers, source_urls=ref.source_urls, fetched_at=ref.fetched_at)
        return self.registry.register(site_id, ref)

    def resolve_media_url(self, site_id: str, image_ref: Union[ImageRef, Dict[str, object]], register: bool = True) -> Optional[str]:
        """Return the same-origin media path for HTTP references only."""
        ref = image_ref if isinstance(image_ref, ImageRef) else ImageRef.from_dict(image_ref)
        if ref.kind != "http":
            return None
        media_id = self.register_image(site_id, ref) if register else self.registry.register(site_id, ref)
        return "/api/media/" + media_id

    def public_media(self, site_id: str, image_ref: Union[ImageRef, Dict[str, object]]) -> Optional[str]:
        """Register a reference and return its public path when previewable."""
        return self.resolve_media_url(site_id, image_ref)

    async def fetch(self, media_id: str, site_id: Optional[str] = None) -> Tuple[bytes, str, str, bool]:
        """Fetch, validate, decrypt, and cache a registered image."""
        descriptor = self.registry.get(media_id)
        if descriptor is None or descriptor.image_ref is None:
            raise ImageError("UNKNOWN_MEDIA", 404, "未知媒体资源")
        if site_id is not None and site_id != descriptor.site_id:
            raise ImageError("UNKNOWN_MEDIA", 404, "未知媒体资源")
        ref = descriptor.image_ref
        hint = str((ref.decrypt or {}).get("ext") or (ref.decrypt or {}).get("convert") or "").lower().lstrip(".")
        cached = self._cached(media_id, descriptor.site_id, hint)
        if cached is not None:
            data, ext = cached
            return data, content_type_for_ext(ext), ext, True
        loop = asyncio.get_event_loop()
        with self._locks_guard:
            saved = self._locks.get(media_id)
            if saved is None or saved[0] is not loop:
                saved = (loop, asyncio.Lock())
                self._locks[media_id] = saved
            lock = saved[1]
        if self._semaphore is None or getattr(self._semaphore, "_loop", loop) is not loop or self._semaphore_limit != self._concurrency_limit():
            self._semaphore_limit = self._concurrency_limit()
            self._semaphore = asyncio.Semaphore(self._semaphore_limit)
        async with lock:
            cached = self._cached(media_id, descriptor.site_id, hint)
            if cached is not None:
                data, ext = cached
                return data, content_type_for_ext(ext), ext, True
            async with self._semaphore:
                data, final_url = await self._load(ref, descriptor.site_id)
            if final_url is not None:
                _safe_url(final_url)
            try:
                decryptor = build_decryptor(ref.decrypt, plugin=None)
                data = decrypt_bytes(data, decryptor)
            except (RuntimeError, ValueError, TypeError, KeyError) as exc:
                raise ImageError("DECRYPT_FAILED", 422, "图片解密失败: " + str(exc)) from exc
            ext = detect_image_ext(data)
            if not is_image_magic(data) or ext is None:
                raise ImageError("NOT_IMAGE", 422, "上游响应不是图片")
            await loop.run_in_executor(None, self._store_cache, media_id, descriptor.site_id, ext, data)
            return data, content_type_for_ext(ext), ext, False

    def _concurrency_limit(self) -> int:
        limit = 8
        if self.settings_provider is not None:
            try:
                settings = self.settings_provider() or {}
                value = settings.get("image_proxy_concurrency") if isinstance(settings, dict) else None
                if value is not None:
                    limit = max(1, min(16, int(value)))
            except (TypeError, ValueError):
                limit = 8
        return limit

    def _store_cache(self, media_id: str, site_id: str, ext: str, data: bytes) -> None:
        self.cache._in_use.add(media_id)
        try:
            self.cache.put(media_id, site_id, ext, data)
            self._maybe_enforce_limit()
        finally:
            self.cache._in_use.discard(media_id)

    def _maybe_enforce_limit(self) -> None:
        now = time.monotonic()
        should_enforce = False
        with self._enforce_lock:
            if now - self._last_enforce_time >= self._enforce_interval:
                self._last_enforce_time = now
                should_enforce = True
        if should_enforce:
            self.cache.enforce_limit()

    def _thread_session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            adapter = HTTPAdapter(pool_connections=24, pool_maxsize=24, max_retries=0)
            session.mount("http://", adapter)
            session.mount("https://", adapter)
            self._local.session = session
        return session

    def _cached(self, media_id: str, site_id: str, hint: str) -> Optional[Tuple[bytes, str]]:
        extensions = (hint,) if hint in CONTENT_TYPES else CONTENT_TYPES.keys()
        for ext in extensions:
            data = self.cache.get(media_id, site_id, ext)
            if data is not None and is_image_magic(data):
                detected = detect_image_ext(data)
                if detected is not None:
                    return data, detected
        return None

    async def _load(self, ref: ImageRef, site_id: str) -> Tuple[bytes, Optional[str]]:
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        if ref.headers:
            headers.update({key: value for key, value in ref.headers.items() if key.lower() != "cookie"})
        config = self.config_provider(site_id) if self.config_provider else {}
        if not isinstance(config, dict):
            config = {}
        referer = ref.referer or config.get("image_referer")
        if referer:
            headers["Referer"] = str(referer)
        cookie = self._cookie(site_id, config)
        if cookie:
            headers["Cookie"] = cookie
        loop = asyncio.get_event_loop()
        try:
            if self.url_loader is not None:
                result = await loop.run_in_executor(None, self.url_loader, ref.url, headers, 15)
                if len(result) > 30 * 1024 * 1024:
                    raise ImageError("TOO_LARGE", 413, "图片超过大小限制")
                return result, None
            response = await loop.run_in_executor(None, self._http_fetch, ref.url, headers, None)
            return response.content, getattr(response, "url", None)
        except requests.Timeout as exc:
            raise ImageError("TIMEOUT", 504, "图片请求超时") from exc
        except requests.RequestException as exc:
            raise ImageError("UPSTREAM", 502, "图片上游请求失败") from exc
        except OSError as exc:
            raise ImageError("UPSTREAM", 502, "图片上游请求失败") from exc

    def _http_fetch(self, url: str, headers: Dict[str, str], proxies) -> requests.Response:
        session = self._thread_session()
        current = _safe_url(url)
        for _ in range(_MAX_REDIRECTS + 1):
            _assert_public_resolution(urlsplit(current).hostname or "")
            try:
                response = session.get(current, headers=headers, timeout=(6, 20),
                                       proxies=proxies, allow_redirects=False)
            except (requests.Timeout, requests.ConnectionError):
                # One quick retry for transient CDN hiccups before surfacing the error.
                time.sleep(0.2)
                response = session.get(current, headers=headers, timeout=(6, 20),
                                       proxies=proxies, allow_redirects=False)
            if response.status_code >= 500:
                from downloader import get_system_proxy
                proxy = get_system_proxy()
                if proxy and proxies is None:
                    response = session.get(current, headers=headers, timeout=(6, 20),
                                           proxies=proxy, allow_redirects=False)
            status = int(getattr(response, "status_code", 0) or 0)
            if status in (301, 302, 303, 307, 308):
                location = ""
                try:
                    location = str((response.headers or {}).get("Location") or "").strip()
                except (AttributeError, TypeError):
                    location = ""
                if not location:
                    raise requests.RequestException("HTTP redirect without Location")
                current = _safe_url(urljoin(current, location))
                continue
            if status != 200:
                raise requests.RequestException("HTTP status {}".format(status))
            final_url = getattr(response, "url", None) or current
            _safe_url(final_url)
            _assert_public_resolution(urlsplit(final_url).hostname or "")
            if len(response.content) > 30 * 1024 * 1024:
                raise ImageError("TOO_LARGE", 413, "图片超过大小限制")
            return response
        raise requests.RequestException("too many redirects")

    def _cookie(self, site_id: str, config: Dict[str, object]) -> Optional[str]:
        if self.cookie_provider is not None:
            value = self.cookie_provider(site_id)
            return value if isinstance(value, str) else None
        site_name = config.get("name") or config.get("site_name")
        if not site_name:
            return None
        settings = self.settings_provider() if self.settings_provider else None
        path = cookies_dir(settings)
        path = Path(path) / (str(site_name) + "_cookie_str.txt")
        try:
            return path.read_text(encoding="utf-8").strip() or None
        except OSError:
            return None


def error_status(error: ImageError) -> int:
    """Return the HTTP status associated with an image error."""
    return error.http_status
