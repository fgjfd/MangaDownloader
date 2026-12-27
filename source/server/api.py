"""Local aiohttp REST/WebSocket API for the modern comic browser.

Successful collection endpoints intentionally use direct JSON values: sites is
an array, jobs is ``{"jobs": [...]}``, and resource endpoints return their
model dictionaries.  All failures use ``{"error": {"code", "message"}}``.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import inspect
import json
import locale
import logging
import mimetypes
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

from aiohttp import web

from server import paths, updater
from server.browser_status import resolve_browser
from server.browse_engine import BrowseError
from server.image_service import ImageError, ensure_public_url, error_status
from server.version import APP_VERSION
from server.models import (ChapterImages, ComicDetail, ComicSummary, DownloadRequest,
                           HomeFeed, JobState, PageResult)
from server.plugin_base import AuthRequiredError, NotSupportedError
from server.refs import REF_RE
from server.site_sessions import SiteError

LOGGER = logging.getLogger(__name__)
_MEDIA_RE = re.compile(r"^[a-f0-9]{24}$")


class APIError(Exception):
    """An expected HTTP error at the API boundary."""

    def __init__(self, status: int, code: str, message: str, details: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


def json_error(status: int, code: str, message: str, details: Any = None) -> web.Response:
    """Build the API's stable error envelope."""
    payload = {"error": {"code": code, "message": message}}
    if details is not None:
        payload["error"]["details"] = details
    return web.json_response(payload, status=status)


def _svc(services: Any, name: str, default: Any = None) -> Any:
    """Read a service from either an object namespace or a dictionary."""
    if isinstance(services, dict):
        return services.get(name, default)
    return getattr(services, name, default)


def _plain(value: Any) -> Any:
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if isinstance(value, list):
        return [_plain(item) for item in value]
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    return value


def _model(value: Any, cls: Any) -> Any:
    if isinstance(value, cls):
        return value
    if isinstance(value, dict):
        return cls.from_dict(value)
    raise ValueError("服务返回了无效的 %s" % cls.__name__)


def _call(service: Any, method: str, *args: Any, **kwargs: Any) -> Any:
    result = getattr(service, method)(*args, **kwargs)
    return result


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def _call_site(services: Any, site_id: str, method_name: str, *args: Any, **kwargs: Any) -> Any:
    """Run a potentially blocking site-plugin call off the aiohttp event loop.

    Site plugins perform synchronous network/browser IO and SiteSessionManager.call()
    waits on a worker Future. Calling it directly in an async handler freezes every
    other request (settings, diagnostics, other sites) until it finishes.
    """
    manager = _svc(services, "session_manager")
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(
        None, lambda: manager.call(site_id, method_name, *args, **kwargs))
    return await _maybe_await(result)


def _info(registry: Any, site_id: str) -> Any:
    try:
        return registry.get_info(site_id)
    except (KeyError, ValueError, AttributeError) as exc:
        raise APIError(404, "NOT_FOUND", "未知站点") from exc


def _ensure_ref(value: str, label: str = "引用") -> str:
    if not isinstance(value, str) or REF_RE.fullmatch(value) is None:
        raise APIError(400, "INVALID_REFERENCE", "%s格式无效" % label)
    return value


def _error_response(exc: BaseException) -> web.Response:
    if isinstance(exc, APIError):
        return json_error(exc.status, exc.code, exc.message, exc.details)
    if isinstance(exc, AuthRequiredError):
        return json_error(401, "AUTH_REQUIRED", str(exc))
    if isinstance(exc, NotSupportedError):
        return json_error(501, "NOT_SUPPORTED", str(exc))
    if isinstance(exc, BrowseError):
        if exc.code == "AUTH_REQUIRED" or "AUTH" in exc.code:
            return json_error(401, exc.code, exc.message)
        if exc.code == "PARSE_EMPTY":
            return json_error(502, exc.code, exc.message)
        return json_error(502, exc.code, exc.message)
    if isinstance(exc, SiteError):
        statuses = {"TIMEOUT": 504, "NOT_FOUND": 404, "SESSION_CLOSED": 503, "PLUGIN_ERROR": 502}
        return json_error(statuses.get(exc.code, 500), exc.code, str(exc))
    if isinstance(exc, ImageError):
        return json_error(error_status(exc), exc.code, exc.message)
    if isinstance(exc, ValueError):
        return json_error(400, "INVALID_REQUEST", str(exc))
    if isinstance(exc, KeyError):
        return json_error(404, "NOT_FOUND", "资源不存在")
    LOGGER.exception("API request failed", exc_info=exc)
    return json_error(500, "INTERNAL_ERROR", "服务器内部错误")


def _site_categories(services: Any, site_id: str, info: Any = None) -> List[Dict[str, Any]]:
    registry = _svc(services, "registry")
    cls = None
    try:
        if registry is not None and hasattr(registry, "get_class"):
            cls = registry.get_class(site_id)
    except (KeyError, ValueError, AttributeError):
        cls = None
    raw = getattr(cls, "CATEGORIES", None) or []
    result = []
    seen = set()
    for index, entry in enumerate(raw):
        if isinstance(entry, dict):
            name = str(entry.get("name") or "").strip()
            cat_id = str(entry.get("id") or entry.get("slug") or name or index).strip()
            url = str(entry.get("url") or "").strip()
            mode = str(entry.get("mode") or "").strip()
            section_id = str(entry.get("section_id") or "").strip()
        elif isinstance(entry, (list, tuple)) and len(entry) >= 2:
            name, url = str(entry[0]).strip(), str(entry[1]).strip()
            cat_id, mode, section_id = name, "", ""
        else:
            continue
        if not name or cat_id in seen:
            continue
        seen.add(cat_id)
        item = {"id": cat_id, "name": name, "url": url}
        if mode:
            item["mode"] = mode
        if section_id:
            item["section_id"] = section_id
        result.append(item)
    return result


def _site_dict(services: Any, info: Any) -> Dict[str, Any]:
    data = _plain(info)
    health_store = _svc(services, "health_store")
    session_manager = _svc(services, "session_manager")
    health = health_store.get(info.site_id) if health_store and hasattr(health_store, "get") else None
    cookies = None
    if session_manager and hasattr(session_manager, "get_cookie_status"):
        cookies = session_manager.get_cookie_status(info.site_id)
    data.update({"health": _plain(health), "cookie_status": _plain(cookies)})
    speed_store = _svc(services, "speed_store")
    speed = speed_store.summary(info.site_id) if speed_store is not None else {}
    speed_ms = speed.get("speed_ms")
    if speed_ms is None and health is not None:
        health_ms = getattr(health, "duration_ms", 0) or 0
        if health_ms > 0:
            speed_ms = round(float(health_ms), 1)
    data.update({"speed_ms": speed_ms, "speed_samples": speed.get("speed_samples", 0),
                 "speed_updated_at": speed.get("speed_updated_at")})
    for key in ("name", "url", "requires_login", "supports_cookie", "login_note", "needs_browser", "site_id", "home_mode", "capabilities"):
        data.setdefault(key, getattr(info, key, None))
    data["automation"] = "browser" if data.get("needs_browser") else "request"
    data["categories"] = _site_categories(services, info.site_id, info)
    return data


def _attach_cover(services: Any, site_id: str, value: Any) -> Dict[str, Any]:
    data = _plain(value)
    cover = getattr(value, "cover", None)
    if cover is None and isinstance(value, dict):
        cover = value.get("cover")
    image_service = _svc(services, "image_service")
    if cover is not None and image_service and hasattr(image_service, "public_media"):
        data["cover_media_url"] = image_service.public_media(site_id, cover)
    else:
        data["cover_media_url"] = None
    return data


def _home_refs(data: Any) -> set:
    refs = set()
    if not isinstance(data, dict):
        return refs
    for section in data.get("sections", []) or []:
        if not isinstance(section, dict):
            continue
        for item in section.get("items", []) or []:
            if not isinstance(item, dict):
                continue
            key = item.get("comic_ref") or item.get("detail_url") or item.get("title")
            if key:
                refs.add(str(key))
    return refs


def _page_has_more(page: int, data: Dict[str, Any], first_loader) -> bool:
    """Disable 'load more' for sites that ignore page=N and repeat page 1."""
    has_items = bool(any(section.get("items") for section in data.get("sections", []) or []))
    if page <= 1 or not has_items or first_loader is None:
        return has_items
    try:
        first = first_loader()
    except (ValueError, TypeError, OSError):
        return has_items
    if first is None:
        return has_items
    first_dict = first.to_dict() if hasattr(first, "to_dict") else first
    if not isinstance(first_dict, dict):
        return has_items
    first_refs = _home_refs(first_dict)
    if first_refs and not (_home_refs(data) - first_refs):
        return False
    return has_items


def _category_cache_stale(site_id: str, cached_feed: Dict[str, Any]) -> bool:
    """Kuaikan tag-page caches from before lazy Nuxt covers were parsed need a refresh."""
    cached_items = [item for section in (cached_feed.get("sections") or [])
                    for item in (section.get("items") or []) if isinstance(item, dict)]
    return (site_id == "kuaikan_crawler" and bool(cached_items)
            and all(not (item.get("cover_media_url") or item.get("cover_url")) for item in cached_items))


def _purge_site_catalogs(services: Any, site_id: str) -> None:
    store = _svc(services, "catalog_store")
    if store is None or not hasattr(store, "purge_site"):
        return
    try:
        store.purge_site(site_id)
    except (OSError, ValueError, TypeError):
        pass


def _comic_cache_stale(site_id: str, cached: Dict[str, Any], has_cookie: bool = False) -> bool:
    """Invalidate old detail snapshots that no longer match site/auth state."""
    if not isinstance(cached, dict):
        return False
    if site_id == "haoduoman_crawler":
        cover = str(cached.get("cover_url") or "").lower()
        title = str(cached.get("title") or "")
        if not cover or any(token in cover for token in ("/static/img/", "234x60", "logo")):
            return True
        return title.endswith("好多漫")
    if site_id == "favcomic_crawler" and has_cookie:
        chapters = [item for item in (cached.get("chapters") or []) if isinstance(item, dict)]
        # A valid-member cookie unlocks all chapters; a cached locked snapshot
        # was produced before the cookie was saved or while the session was stale.
        return bool(chapters) and any(item.get("locked") for item in chapters)
    return False


def _attach_home(services: Any, feed: HomeFeed) -> Dict[str, Any]:
    data = feed.to_dict()
    for section in data.get("sections", []):
        for item in section.get("items", []):
            item.update(_attach_cover(services, feed.site_id, item))
    return data


def _attach_page(services: Any, page: PageResult) -> Dict[str, Any]:
    data = page.to_dict()
    data["items"] = [_attach_cover(services, page.site_id, item) for item in page.items]
    return data


def _site_infos(services: Any) -> List[Any]:
    registry = _svc(services, "registry")
    infos = list(registry.get_all_infos()) if hasattr(registry, "get_all_infos") else list(registry.refresh())
    # Hide broken/unloaded plugin files (empty name or load_error) so no "unknown site" card appears.
    return [info for info in infos if not getattr(info, "load_error", None) and (getattr(info, "name", "") or getattr(info, "site_id", ""))]


def _job_dict(job: Any) -> Dict[str, Any]:
    return _plain(job)


def _require_site(services: Any, site_id: str) -> Any:
    return _info(_svc(services, "registry"), site_id)


async def _json_body(request: web.Request) -> Dict[str, Any]:
    try:
        value = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError, ValueError) as exc:
        raise APIError(400, "INVALID_JSON", "请求体必须是有效 JSON") from exc
    if not isinstance(value, dict):
        raise APIError(400, "INVALID_REQUEST", "请求体必须是 JSON 对象")
    return value


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _normalize_host(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    host = value.strip().lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return host or None


def _origin_parts(origin: str) -> Optional[Tuple[str, int]]:
    try:
        parsed = urlsplit(origin)
        scheme = parsed.scheme.lower()
        if scheme not in _DEFAULT_PORTS:
            return None
        if parsed.username is not None or parsed.password is not None:
            return None
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            return None
        hostname = _normalize_host(parsed.hostname)
        port = parsed.port
    except ValueError:
        return None
    if hostname not in _LOOPBACK_HOSTS:
        return None
    return hostname, port if port is not None else _DEFAULT_PORTS[scheme]


def _request_target_parts(request: web.Request) -> Optional[Tuple[str, int]]:
    raw_host = request.headers.get("Host")
    try:
        if raw_host:
            parsed = urlsplit("//" + raw_host.strip())
            if parsed.username is not None or parsed.password is not None:
                return None
            if parsed.path or parsed.query or parsed.fragment:
                return None
            hostname = _normalize_host(parsed.hostname)
            port = parsed.port
        else:
            url = request.url
            hostname = _normalize_host(url.host)
            port = url.port
    except ValueError:
        return None
    if hostname not in _LOOPBACK_HOSTS:
        return None
    if port is None:
        port = _DEFAULT_PORTS.get(request.scheme.lower(), 80)
    return hostname, port


def _origin_allowed(request: web.Request) -> bool:
    origin = request.headers.get("Origin")
    if not origin:
        return True
    origin_parts = _origin_parts(origin.strip())
    if origin_parts is None:
        return False
    target_parts = _request_target_parts(request)
    if target_parts is None:
        return False
    return origin_parts[1] == target_parts[1]


def _authenticated(request: web.Request, token: str) -> bool:
    supplied = request.headers.get("X-App-Token") or request.cookies.get("app_session")
    if not supplied:
        auth = request.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            supplied = auth[7:].strip()
    return bool(supplied and secrets.compare_digest(str(supplied), token))


def _command_text(value: Any) -> str:
    """子进程输出统一转文本，兼容 bytes 和被插件改写成文本模式的 str。"""
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8-sig")
        except UnicodeDecodeError:
            return value.decode(locale.getpreferredencoding(False) or "utf-8", errors="replace")
    return str(value or "")


def _normalize_picked_folder(value: Any) -> Optional[str]:
    """Normalize a folder-picker result while preserving nested directories."""
    text = str(value or "").strip().strip('"').strip("'")
    if not text:
        return None
    text = os.path.expandvars(os.path.expanduser(text))
    try:
        return os.path.normpath(text) or None
    except (OSError, ValueError):
        return text or None


def _cache_file_count(root: Any) -> int:
    if root is None:
        return 0
    try:
        path = Path(str(root))
        if not path.is_dir():
            return 0
        return sum(1 for item in path.rglob("*.json") if item.is_file())
    except (OSError, TypeError, ValueError):
        return 0


def _safe_file(root: Path, tail: str) -> Optional[Path]:
    candidate = (root / tail).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        return None
    return candidate


def _external_url_allowed(site_url: str, target_url: str) -> bool:
    """Allow only http(s) links on the site's own host/domain (for system-browser fallback)."""
    try:
        site = urlsplit(site_url or "")
        target = urlsplit(target_url or "")
    except ValueError:
        return False
    if target.scheme not in ("http", "https") or not target.hostname:
        return False
    if target.username is not None or target.password is not None:
        return False
    site_host = (site.hostname or "").lower()
    target_host = target.hostname.lower()
    if not site_host:
        return False
    if target_host == site_host:
        return True
    # treat IP literals / single-label hosts strictly; otherwise allow subdomains of the site's base domain
    if site_host.replace(".", "").isdigit() or site_host.count(".") < 2:
        return False
    base = ".".join(site_host.split(".")[-2:])
    return target_host.endswith("." + base)


def create_app(services: Any, static_dir: Optional[str] = None, token: Optional[str] = None) -> web.Application:
    """Create the local API application from an object or service dictionary."""
    app = web.Application()
    static_root = Path(static_dir or _svc(services, "static_dir") or "web_dist").resolve()
    app["services"] = services
    app["token"] = token or _svc(services, "token") or "test-token"
    app["static_dir"] = static_root

    health_progress_path = _svc(services, "health_progress_path")
    health_progress_lock = threading.RLock()
    health_progress = {
        "running": False, "mode": None, "site_id": None, "total": 0, "completed": 0,
        "current_site": None, "current_site_name": None, "current_step": None,
        "started_ms": None, "finished_ms": None, "results": {}, "errors": [], "interrupted": False,
    }
    if health_progress_path:
        try:
            existing = json.loads(Path(health_progress_path).read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                for key in list(health_progress):
                    if key in existing:
                        health_progress[key] = existing[key]
                if health_progress.get("running"):
                    health_progress.update(running=False, current_site=None, current_site_name=None,
                                           current_step=None, interrupted=True)
                    errors = list(health_progress.get("errors") or [])
                    errors.append("上次检测在应用关闭时中断，已保存此前进度")
                    health_progress["errors"] = errors
        except (OSError, ValueError):
            pass

    def health_progress_snapshot():
        with health_progress_lock:
            snap = dict(health_progress)
            snap["results"] = dict(health_progress.get("results") or {})
            snap["errors"] = list(health_progress.get("errors") or [])
            return snap

    def persist_health_progress():
        if not health_progress_path:
            return
        with health_progress_lock:
            try:
                snap = health_progress_snapshot()
                target = Path(health_progress_path)
                target.parent.mkdir(parents=True, exist_ok=True)
                temp = target.with_suffix(target.suffix + ".tmp")
                temp.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(str(temp), str(target))
            except OSError:
                pass

    @web.middleware
    async def boundary(request: web.Request, handler: Any) -> web.StreamResponse:
        if request.path.startswith("/api/"):
            if not _origin_allowed(request):
                return json_error(403, "FORBIDDEN_ORIGIN", "拒绝跨站请求")
            if not _authenticated(request, app["token"]):
                return json_error(401, "UNAUTHORIZED", "需要有效的应用令牌")
        try:
            return await handler(request)
        except (APIError, AuthRequiredError, NotSupportedError, BrowseError, SiteError, ImageError, ValueError, KeyError) as exc:
            return _error_response(exc)
        except Exception as exc:  # noqa: BROAD_EXCEPT_OK
            return _error_response(exc)

    app.middlewares.append(boundary)

    async def index(request: web.Request) -> web.StreamResponse:
        requested = request.query.get("token")
        if requested is not None:
            if not secrets.compare_digest(requested, app["token"]):
                return json_error(401, "UNAUTHORIZED", "需要有效的应用令牌")
            response = web.HTTPFound("/")
            response.set_cookie("app_session", app["token"], httponly=True, samesite="Strict", path="/")
            return response
        path = static_root / "index.html"
        if not path.is_file():
            return web.Response(status=503, text="frontend not built", content_type="text/plain")
        return web.FileResponse(path, headers={"Cache-Control": "no-cache"})

    async def assets(request: web.Request) -> web.StreamResponse:
        path = _safe_file(static_root / "assets", request.match_info.get("tail", ""))
        if path is None or not path.is_file():
            return json_error(404, "NOT_FOUND", "资源不存在")
        content_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        headers = {"Content-Type": content_type, "Cache-Control": "public, max-age=31536000, immutable"}
        return web.FileResponse(path, headers=headers)

    async def site_icon(request: web.Request) -> web.StreamResponse:
        name = request.match_info.get("icon", "")
        if name not in ("favicon.ico", "favicon.png", "apple-touch-icon.png",
                        "icon-192.png", "icon-256.png", "icon-512.png", "reward_qrcode.png"):
            raise APIError(404, "NOT_FOUND", "资源不存在")
        path = static_root / name
        if not path.is_file():
            raise APIError(404, "NOT_FOUND", "资源不存在")
        content_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        return web.FileResponse(path, headers={"Content-Type": content_type, "Cache-Control": "public, max-age=86400"})

    async def spa_fallback(request: web.Request) -> web.StreamResponse:
        if "text/html" not in request.headers.get("Accept", ""):
            raise APIError(404, "NOT_FOUND", "路径不存在")
        return await index(request)

    async def health(request: web.Request) -> web.Response:
        health_store = _svc(services, "health_store")
        values = health_store.to_dict() if health_store and hasattr(health_store, "to_dict") else {}
        infos = _site_infos(services)
        return web.json_response({"ok": True, "version": APP_VERSION, "sites_count": len(infos), "web_assets_ok": (static_root / "index.html").is_file(), "sites": values})

    async def sites(request: web.Request) -> web.Response:
        return web.json_response([_site_dict(services, info) for info in _site_infos(services)])

    async def refresh_sites(request: web.Request) -> web.Response:
        infos = _svc(services, "registry").refresh()
        return web.json_response({"sites": [_site_dict(services, info) for info in infos]})

    async def upload_sites(request: web.Request) -> web.Response:
        body = await _json_body(request)
        files = body.get("files")
        if not isinstance(files, list):
            raise APIError(400, "INVALID_REQUEST", "files必须是数组")
        added, skipped, errors = [], [], []
        for item in files:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not isinstance(item.get("content"), str):
                errors.append({"name": str(item.get("name", "")) if isinstance(item, dict) else "", "error": "文件格式无效"})
                continue
            name, content = item["name"], item["content"]
            try:
                added.append(_svc(services, "registry").add_site_content(name, content))
            except ValueError as exc:
                if "已存在" in str(exc):
                    skipped.append({"name": name, "reason": str(exc)})
                else:
                    errors.append({"name": name, "error": str(exc)})
        return web.json_response({"added": added, "skipped": skipped, "errors": errors})

    async def delete_site(request: web.Request) -> web.Response:
        site_id = request.match_info["site_id"]
        info = _require_site(services, site_id)
        site_name = str(getattr(info, "name", "") or "")
        _svc(services, "registry").remove_site(site_id)
        manager = _svc(services, "session_manager")
        if manager and hasattr(manager, "close"):
            try:
                manager.close(site_id)
            except (KeyError, SiteError):
                pass
        removed_files = []
        if site_name:
            cookie_dirs = []
            try:
                config_store = _svc(services, "config_store")
                settings = config_store.load() if config_store else {}
                configured = str(settings.get("cookies_dir") or "cookies")
                configured_path = Path(configured)
                data_root = Path(str(_svc(services, "data_dir") or paths.data_dir()))
                if configured_path.is_absolute():
                    candidates = [configured_path]
                else:
                    candidates = [configured_path, data_root / configured_path,
                                  paths.app_dir() / configured_path, paths.data_dir() / configured_path]
                if manager is not None and hasattr(manager, "_paths"):
                    candidates.append(Path(manager._paths()[1]))
                for candidate in candidates:
                    if candidate not in cookie_dirs:
                        cookie_dirs.append(candidate)
            except (OSError, ValueError, TypeError, AttributeError):
                pass
            for directory in cookie_dirs:
                for suffix in ("_cookie_str.txt", "_cookies.json"):
                    target = directory / (site_name + suffix)
                    try:
                        if target.is_file():
                            target.unlink()
                            removed_files.append(str(target))
                    except OSError:
                        pass
        catalog = _svc(services, "catalog_store")
        if catalog is not None and hasattr(catalog, "purge_site"):
            try:
                catalog.purge_site(site_id)
            except (OSError, ValueError):
                pass
        media_ids = []
        media_registry = _svc(services, "media_registry")
        if media_registry is not None and hasattr(media_registry, "purge_site"):
            try:
                media_ids = media_registry.purge_site(site_id) or []
            except (OSError, ValueError):
                pass
        media_cache = _svc(services, "media_cache")
        if media_cache is not None and hasattr(media_cache, "purge_site"):
            try:
                media_cache.purge_site(site_id, media_ids)
            except (OSError, ValueError):
                pass
        health_store = _svc(services, "health_store")
        if health_store is not None and hasattr(health_store, "remove"):
            try:
                health_store.remove(site_id)
            except (OSError, ValueError):
                pass
        with health_progress_lock:
            health_progress.get("results", {}).pop(site_id, None)
            health_progress["total"] = max(0, int(health_progress.get("total") or 0) - 1)
        persist_health_progress()
        hub = _svc(services, "event_hub")
        if hub:
            hub.publish({"type": "sites.updated", "data": [_site_dict(services, item) for item in _site_infos(services)]})
            if health_store is not None:
                hub.publish({"type": "health.updated", "data": {"sites": health_store.to_dict()}})
        return web.json_response({"ok": True, "removed_files": removed_files})

    async def open_dir(request: web.Request) -> web.Response:
        path = str(_svc(services, "sites_dir", getattr(_svc(services, "registry"), "sites_dir", "")))
        opener = _svc(services, "opener")
        if opener:
            opener(path)
        elif hasattr(os, "startfile"):
            os.startfile(path)
        else:
            raise APIError(501, "NOT_SUPPORTED", "当前平台不支持打开目录")
        return web.json_response({"ok": True})

    async def home(request: web.Request) -> web.Response:
        site_id = request.match_info["site_id"]
        _require_site(services, site_id)
        show_images_default = False
        try:
            config_store = _svc(services, "config_store")
            settings_value = config_store.load() if config_store else {}
            show_images_default = str((settings_value or {}).get("show_images", "on")).lower() == "on"
        except (OSError, TypeError, ValueError, AttributeError):
            show_images_default = False
        health_store = _svc(services, "health_store")
        health_item = None
        if health_store is not None and hasattr(health_store, "get"):
            try:
                health_item = health_store.get(site_id)
            except (KeyError, ValueError):
                health_item = None
        status_value = getattr(health_item, "status", None)
        if status_value is None and isinstance(health_item, dict):
            status_value = health_item.get("status")
        if status_value == "unavailable":
            return web.json_response({
                "site_id": site_id, "status": "error", "sections": [], "fallback": "search",
                "notice": "该站点当前网络不可用，请使用 VPN（或代理）后重试。",
                "show_images_default": show_images_default,
                "error": {"code": "VPN_REQUIRED", "message": "该站点当前网络不可用，请使用 VPN 后重试"},
            })
        try:
            page = int(request.query.get("page", "1"))
        except ValueError:
            page = 1
        refresh = str(request.query.get("refresh", "0")).lower() in ("1", "true", "yes", "on")
        store = _svc(services, "catalog_store")
        if store is not None and page == 1 and not refresh:
            cached = None
            try:
                if hasattr(store, "load_home_cached"):
                    cached = store.load_home_cached(site_id)
                elif hasattr(store, "load_home"):
                    cached = store.load_home()
            except (ValueError, TypeError):
                cached = None
            if cached is not None and (not getattr(cached, "site_id", "") or cached.site_id == site_id):
                data = _attach_home(services, cached)
                data["cached"] = True
                data["show_images_default"] = show_images_default
                data["page"] = page
                data["has_more"] = bool(any(section.get("items") for section in data.get("sections", [])))
                return web.json_response(data)
        try:
            result = await _call_site(services, site_id, "get_home_feed", page, timeout=45)
            feed = _model(result, HomeFeed)
            data = _attach_home(services, feed)
            data["site_id"] = site_id
            if store is not None and page == 1 and hasattr(store, "save_home") and getattr(feed, "status", "ok") != "error":
                payload = feed.to_dict()
                payload["site_id"] = site_id
                store.save_home(payload)
            data["cached"] = False
            data["show_images_default"] = show_images_default
            data["page"] = page

            def _first_home():
                if store is None:
                    return None
                if hasattr(store, "load_home_cached"):
                    return store.load_home_cached(site_id)
                if hasattr(store, "load_home"):
                    return store.load_home()
                return None
            data["has_more"] = _page_has_more(page, data, _first_home)
            return web.json_response(data)
        except NotSupportedError as exc:
            return web.json_response({"site_id": site_id, "status": "search_only", "notice": str(exc), "sections": [], "fallback": "search", "show_images_default": show_images_default})
        except (BrowseError, SiteError, asyncio.TimeoutError) as exc:
            message = str(exc)
            return web.json_response({"site_id": site_id, "status": "error", "sections": [], "notice": "首页推荐加载失败：" + message, "fallback": "search", "show_images_default": show_images_default, "error": {"code": getattr(exc, "code", "HOME_ERROR"), "message": message}})

    async def search(request: web.Request) -> web.Response:
        site_id = request.match_info["site_id"]
        site_info = _require_site(services, site_id)
        query = request.query.get("q", "").strip()
        if not query:
            raise APIError(400, "INVALID_REQUEST", "q不能为空")
        # 浏览器站点首个请求要启动无头浏览器（登录态页面更慢），30 秒容易误判超时
        timeout = 60 if getattr(site_info, "needs_browser", False) else 30
        result = await _call_site(services, site_id, "search_comics", query,
                                  int(request.query.get("page", "1")), timeout=timeout)
        return web.json_response(_attach_page(services, _model(result, PageResult)))

    async def comic(request: web.Request) -> web.Response:
        site_id, comic_ref = request.match_info["site_id"], _ensure_ref(request.match_info["comic_ref"], "漫画引用")
        _require_site(services, site_id)
        store = _svc(services, "catalog_store")
        refresh = str(request.query.get("refresh", "0")).lower() in ("1", "true", "yes", "on")
        detail = None
        cached = None
        used_cache = False
        has_cookie = False
        if site_id == "favcomic_crawler":
            cookie_manager = _svc(services, "session_manager")
            if cookie_manager and hasattr(cookie_manager, "get_cookie_status"):
                try:
                    has_cookie = bool(cookie_manager.get_cookie_status(site_id).get("has_cookie_str"))
                except (KeyError, ValueError, SiteError):
                    has_cookie = False
        if store is not None and not refresh:
            loader = getattr(store, "load_comic_cached", None) or getattr(store, "load_comic", None)
            if callable(loader):
                cached = loader(comic_ref)
        if (isinstance(cached, dict)
                and (not cached.get("site_id") or cached.get("site_id") == site_id)
                and not _comic_cache_stale(site_id, cached, has_cookie)):
            try:
                detail = ComicDetail.from_dict(cached)
                used_cache = detail is not None
            except (TypeError, ValueError, KeyError):
                detail = None
        if detail is None:
            detail = _model(await _call_site(services, site_id, "get_comic_detail", comic_ref), ComicDetail)
            if store is not None and hasattr(store, "save_comic"):
                store.save_comic(comic_ref, detail)
        info = _info(_svc(services, "registry"), site_id)
        data = _attach_cover(services, site_id, detail)
        data["chapters"] = [_plain(chapter) for chapter in detail.chapters]
        data["preview_supported"] = detail.preview_supported
        data["preview_reason"] = detail.preview_reason
        data["browser_fallback"] = "browser_fallback" in (getattr(info, "capabilities", None) or [])
        data["site_url"] = getattr(info, "url", "") or ""
        data["cached"] = used_cache and not refresh
        return web.json_response(data)

    async def chapter_images(request: web.Request) -> web.Response:
        site_id = request.match_info["site_id"]
        comic_ref = _ensure_ref(request.match_info["comic_ref"], "漫画引用")
        chapter_ref = _ensure_ref(request.match_info["chapter_ref"], "章节引用")
        _require_site(services, site_id)
        try:
            offset, limit = int(request.query.get("offset", "0")), int(request.query.get("limit", "20"))
        except ValueError as exc:
            raise APIError(400, "INVALID_REQUEST", "offset和limit必须是整数") from exc
        if offset < 0 or limit < 1 or limit > 100:
            raise APIError(400, "INVALID_REQUEST", "offset必须非负且limit范围为1到100")
        store = _svc(services, "catalog_store")
        cached = store.load_chapter(chapter_ref) if store else None
        detail_data = store.load_comic(comic_ref) if store else None
        if detail_data is None:
            detail = _model(await _call_site(services, site_id, "get_comic_detail", comic_ref), ComicDetail)
            detail_data = detail.to_dict()
            if store:
                store.save_comic(comic_ref, detail)
        if detail_data is not None and not any(item.get("chapter_ref") == chapter_ref for item in detail_data.get("chapters", [])):
            raise APIError(404, "NOT_FOUND", "章节不属于该漫画")
        if cached is None:
            result = await _call_site(services, site_id, "get_chapter_images", chapter_ref, timeout=60)
            images = _model(result, ChapterImages)
            if store:
                store.save_chapter(chapter_ref, images)
        else:
            images = _model(cached, ChapterImages)
        data = images.to_dict()
        public = []
        image_service = _svc(services, "image_service")
        if images.preview_supported:
            for index, image in enumerate(images.images, 1):
                public.append({"index": index, "media_url": image_service.public_media(site_id, image) if image.kind == "http" and image_service else None, "source_url": image.url})
        data.update({"images": public[offset:offset + limit], "total": len(public), "offset": offset, "limit": limit, "has_more": offset + limit < len(public)})
        return web.json_response(data)

    async def create_job(request: web.Request) -> web.Response:
        body = await _json_body(request)
        site_id, comic_ref = str(body.get("site_id", "")), _ensure_ref(body.get("comic_ref", ""), "漫画引用")
        site_info = _require_site(services, site_id)
        if "browser_fallback" in (getattr(site_info, "capabilities", None) or []):
            raise APIError(409, "BROWSER_FALLBACK", "该站点请使用最原始的浏览器方式打开章节查看或保存")
        chapter_refs = body.get("chapter_refs")
        if not isinstance(chapter_refs, list) or not chapter_refs:
            raise APIError(400, "INVALID_REQUEST", "chapter_refs不能为空")
        chapter_refs = [_ensure_ref(item, "章节引用") for item in chapter_refs]
        store = _svc(services, "catalog_store")
        detail_data = store.load_comic(comic_ref) if store else None
        if detail_data is None:
            detail = _model(await _call_site(services, site_id, "get_comic_detail", comic_ref), ComicDetail)
            detail_data = detail.to_dict()
            if store:
                store.save_comic(comic_ref, detail)
        chapters = {item.get("chapter_ref"): item for item in detail_data.get("chapters", [])}
        if any(ref not in chapters for ref in chapter_refs):
            raise APIError(400, "INVALID_REQUEST", "存在不属于该漫画的章节")
        options = dict(body.get("options") or {})
        site_info = _info(_svc(services, "registry"), site_id)
        site_config = getattr(_svc(services, "registry").get_class(site_id), "CONFIG", {}) or {}
        options.update({"chapters": [chapters[ref] for ref in chapter_refs], "site_name": getattr(site_info, "name", site_id), "comic_title": detail_data.get("title", comic_ref),
                        "browser_render": bool(site_config.get("browser_render")) or site_config.get("render_mode") == "blob_hook"})
        cover = detail_data.get("cover")
        image_service = _svc(services, "image_service")
        if cover and image_service:
            public_cover = image_service.public_media(site_id, cover)
            if public_cover:
                options["cover_media_id"] = str(public_cover).rsplit("/", 1)[-1]
        request_model = DownloadRequest(site_id=site_id, comic_ref=comic_ref, chapter_refs=chapter_refs, options=options, dry_run=bool(options.get("dry_run")))
        job = _svc(services, "job_manager").submit(request_model)
        return web.json_response(_job_dict(job), status=202)

    async def jobs(request: web.Request) -> web.Response:
        manager = _svc(services, "job_manager")
        return web.json_response({"jobs": [_job_dict(item) for item in manager.list()]})

    async def job(request: web.Request) -> web.Response:
        value = _svc(services, "job_manager").get(request.match_info["job_id"])
        if value is None:
            raise APIError(404, "NOT_FOUND", "任务不存在")
        return web.json_response(_job_dict(value))

    async def job_action(request: web.Request) -> web.Response:
        manager, job_id = _svc(services, "job_manager"), request.match_info["job_id"]
        action = request.match_info["action"]
        try:
            if action == "cancel":
                current = manager.get(job_id)
                if current is None:
                    raise APIError(404, "NOT_FOUND", "任务不存在")
                if current.status in ("completed", "failed", "cancelled"):
                    raise APIError(409, "CONFLICT", "任务已结束")
                value = manager.cancel(job_id)
            elif action == "retry-failed":
                value = manager.retry_failed(job_id)
            elif action == "redownload":
                if not hasattr(manager, "redownload"):
                    raise APIError(501, "NOT_SUPPORTED", "当前任务管理器不支持重新下载")
                value = manager.redownload(job_id)
            else:
                raise APIError(404, "NOT_FOUND", "任务操作不存在")
        except (KeyError, ValueError) as exc:
            raise APIError(409, "CONFLICT", str(exc)) from exc
        return web.json_response(_job_dict(value), status=202 if action in ("retry-failed", "redownload") else 200)

    async def clear_job_history(request: web.Request) -> web.Response:
        manager = _svc(services, "job_manager")
        if manager is None or not hasattr(manager, "clear_history"):
            raise APIError(501, "NOT_SUPPORTED", "当前任务管理器不支持批量删除历史记录")
        deleted = manager.clear_history()
        return web.json_response({"ok": True, "deleted": len(deleted), "ids": deleted})

    async def delete_job(request: web.Request) -> web.Response:
        manager, job_id = _svc(services, "job_manager"), request.match_info["job_id"]
        try:
            if not hasattr(manager, "delete"):
                raise APIError(501, "NOT_SUPPORTED", "当前任务管理器不支持删除记录")
            manager.delete(job_id)
        except KeyError as exc:
            raise APIError(404, "NOT_FOUND", "任务不存在") from exc
        except ValueError as exc:
            raise APIError(409, "CONFLICT", str(exc)) from exc
        return web.json_response({"ok": True, "id": job_id})

    async def open_job_log(request: web.Request) -> web.Response:
        manager, job_id = _svc(services, "job_manager"), request.match_info["job_id"]
        if manager.get(job_id) is None:
            raise APIError(404, "NOT_FOUND", "任务不存在")
        log_path = None
        if hasattr(manager, "ensure_log_file"):
            log_path = manager.ensure_log_file(job_id)
        if not log_path:
            raise APIError(409, "NO_LOG", "该任务没有可打开的日志文件")
        opener = _svc(services, "opener")
        if opener:
            opener(str(log_path))
        elif hasattr(os, "startfile"):
            try:
                os.startfile(str(log_path))
            except OSError as exc:
                raise APIError(500, "OPEN_FAILED", "无法打开日志文件: " + str(exc)) from exc
        else:
            raise APIError(501, "NOT_SUPPORTED", "当前平台不支持打开日志文件")
        return web.json_response({"ok": True, "path": str(log_path)})

    async def ai_schema(request: web.Request) -> web.Response:
        return web.json_response({
            "name": "comic-downloader-ai-api",
            "version": APP_VERSION,
            "description": "Local AI-callable API for 通用漫画下载器. Authenticate with X-App-Token, Authorization: Bearer <token>, or app_session cookie.",
            "tools": {
                "list_sites": {"method": "GET", "path": "/api/sites", "description": "List all sites with health, automation mode, capabilities and categories."},
                "overview": {"method": "GET", "path": "/api/ai/overview", "description": "Sites + categories + job summary."},
                "get_home": {"method": "GET", "path": "/api/sites/{site_id}/home", "query": {"refresh": "0|1", "page": "1"}, "description": "Site home feed; cached for 24h unless refresh=1."},
                "get_categories": {"method": "GET", "path": "/api/ai/sites/{site_id}/categories", "description": "Category list recorded in the crawler file."},
                "get_category": {"method": "GET", "path": "/api/ai/sites/{site_id}/categories/{category_id}", "query": {"page": "1"}, "description": "Fetch comics for one category."},
                "search": {"method": "GET", "path": "/api/sites/{site_id}/search", "query": {"q": "keyword", "page": "1"}, "description": "Search comics on a site."},
                "get_comic": {"method": "GET", "path": "/api/sites/{site_id}/comics/{comic_ref}", "description": "Comic metadata + chapter list."},
                "get_chapter_images": {"method": "GET", "path": "/api/sites/{site_id}/comics/{comic_ref}/chapters/{chapter_ref}/images", "query": {"offset": "0", "limit": "20"}, "description": "Previewable chapter image URLs."},
                "create_download": {"method": "POST", "path": "/api/jobs", "body": {"site_id": "", "comic_ref": "", "chapter_refs": [""], "options": {}}},
                "list_jobs": {"method": "GET", "path": "/api/jobs"},
                "get_job": {"method": "GET", "path": "/api/jobs/{job_id}"},
                "cancel_job": {"method": "POST", "path": "/api/jobs/{job_id}/cancel"},
                "retry_failed_job": {"method": "POST", "path": "/api/jobs/{job_id}/retry-failed"},
                "redownload_job": {"method": "POST", "path": "/api/jobs/{job_id}/redownload"},
                "delete_job": {"method": "DELETE", "path": "/api/jobs/{job_id}"},
                "open_job_log": {"method": "POST", "path": "/api/jobs/{job_id}/open-log"},
                "read_job_log": {"method": "GET", "path": "/api/ai/jobs/{job_id}/log"},
                "inspect_page": {"method": "POST", "path": "/api/ai/browser/inspect", "body": {"url": "https://example.com/", "headless": True, "wait_ms": 1200, "wait_for": "", "scroll": 0, "html_path": "", "screenshot_path": "", "keep_open_ms": 0}, "description": "Automatically open Chromium to inspect a page structure and optionally save HTML/screenshot."},
                "health_check": {"method": "POST", "path": "/api/health/check", "body": {"site_id": "optional"}},
                "health_status": {"method": "GET", "path": "/api/health/check/status"},
                "clear_cache": {"method": "POST", "path": "/api/system/clear-cache", "description": "Clear media and catalog caches without touching cookies, settings, jobs, or downloads."},
            },
        })

    async def ai_overview(request: web.Request) -> web.Response:
        sites = [_site_dict(services, info) for info in _site_infos(services)]
        manager = _svc(services, "job_manager")
        jobs = manager.snapshot() if manager is not None and hasattr(manager, "snapshot") else []
        counts = {}
        for job in jobs:
            status = str(job.get("status") or "unknown")
            counts[status] = counts.get(status, 0) + 1
        return web.json_response({"version": APP_VERSION, "site_count": len(sites),
                                  "sites": sites, "jobs_count": len(jobs), "job_status_counts": counts})

    async def ai_categories(request: web.Request) -> web.Response:
        site_id = request.match_info["site_id"]
        info = _require_site(services, site_id)
        return web.json_response({"site_id": site_id, "name": getattr(info, "name", site_id),
                                  "categories": _site_categories(services, site_id, info)})

    async def ai_category_feed(request: web.Request) -> web.Response:
        site_id = request.match_info["site_id"]
        category_id = request.match_info["category_id"]
        _require_site(services, site_id)
        try:
            page = max(1, int(request.query.get("page", "1")))
        except ValueError:
            page = 1
        refresh = str(request.query.get("refresh", "0")).lower() in ("1", "true", "yes", "on")
        categories = _site_categories(services, site_id)
        if not any(item.get("id") == category_id or item.get("name") == category_id for item in categories):
            raise APIError(404, "CATEGORY_NOT_FOUND", "分类不存在")
        store = _svc(services, "catalog_store")
        if store is not None and not refresh and hasattr(store, "load_category_cached"):
            try:
                cached_feed = store.load_category_cached(site_id, category_id, page)
            except (ValueError, TypeError):
                cached_feed = None
            if isinstance(cached_feed, dict) and not _category_cache_stale(site_id, cached_feed):
                return web.json_response(cached_feed)
        result = await _call_site(
            services, site_id, "get_category_feed", category_id, page, timeout=60)
        feed = _model(result, HomeFeed)
        data = _attach_home(services, feed)
        data["site_id"] = site_id
        data["category_id"] = category_id
        data["category_name"] = next((item.get("name") for item in categories
                                      if item.get("id") == category_id or item.get("name") == category_id), category_id)
        data["page"] = page
        def _first_category():
            if store is None or not hasattr(store, "load_category_cached"):
                return None
            return store.load_category_cached(site_id, category_id, 1)
        data["has_more"] = _page_has_more(page, data, _first_category)
        data["cached"] = False
        if store is not None and hasattr(store, "save_category") and data.get("sections"):
            try:
                store.save_category(site_id, category_id, data, page)
            except (ValueError, TypeError):
                pass
        return web.json_response(data)

    async def ai_job_log(request: web.Request) -> web.Response:
        manager, job_id = _svc(services, "job_manager"), request.match_info["job_id"]
        if manager.get(job_id) is None:
            raise APIError(404, "NOT_FOUND", "任务不存在")
        path = manager.ensure_log_file(job_id) if hasattr(manager, "ensure_log_file") else None
        if not path:
            raise APIError(409, "NO_LOG", "该任务没有日志文件")
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise APIError(500, "READ_FAILED", "读取日志失败: " + str(exc)) from exc
        return web.Response(text=text, content_type="text/plain", charset="utf-8")

    async def ai_browser_inspect(request: web.Request) -> web.Response:
        body = await _json_body(request)
        raw_url = str(body.get("url") or "").strip()
        try:
            url = ensure_public_url(raw_url)
        except ImageError as exc:
            status = 400 if exc.code in ("UNSAFE_URL", "NOT_URL") else 400
            raise APIError(status, exc.code, exc.message) from exc
        from server.browser_inspector import inspect_page
        loop = asyncio.get_event_loop()
        kwargs = {
            "headless": bool(body.get("headless", True)),
            "timeout": int(body.get("timeout", 20000) or 20000),
            "wait_ms": int(body.get("wait_ms", 1200) or 0),
            "wait_for": str(body.get("wait_for") or "") or None,
            "scroll": int(body.get("scroll", 0) or 0),
            "screenshot_path": str(body.get("screenshot_path") or "") or None,
            "html_path": str(body.get("html_path") or "") or None,
            "keep_open_ms": int(body.get("keep_open_ms", 0) or 0),
            "include_all_links": bool(body.get("include_all_links", False)),
        }
        result = await loop.run_in_executor(None, lambda: inspect_page(url, **kwargs))
        return web.json_response(result)

    async def open_job_folder(request: web.Request) -> web.Response:
        job = _svc(services, "job_manager").get(request.match_info["job_id"])
        if job is None:
            raise APIError(404, "NOT_FOUND", "任务不存在")
        result = _plain(job).get("result") or {}
        path = result.get("output_dir")
        if job.dry_run or not path or not os.path.isdir(path):
            raise APIError(409, "NO_OUTPUT", "任务没有可打开的输出目录")
        opener = _svc(services, "opener")
        if opener:
            opener(path)
        elif hasattr(os, "startfile"):
            os.startfile(path)
        else:
            raise APIError(501, "NOT_SUPPORTED", "当前平台不支持打开目录")
        return web.json_response({"ok": True, "path": path})

    async def settings(request: web.Request) -> web.Response:
        store = _svc(services, "config_store")
        if request.method == "GET":
            return web.json_response(store.load())
        saved = store.save(await _json_body(request))
        manager = _svc(services, "job_manager")
        if manager is not None and hasattr(manager, "refresh_concurrency"):
            try:
                manager.refresh_concurrency()
            except (AttributeError, TypeError, ValueError):
                pass
        return web.json_response(saved)

    async def browser_status(request: web.Request) -> web.Response:
        store = _svc(services, "config_store")
        try:
            settings_value = store.load() if store else {}
        except (OSError, ValueError):
            settings_value = {}
        return web.json_response(resolve_browser(settings_value))

    async def cookie(request: web.Request) -> web.Response:
        site_id = request.match_info["site_id"]
        _require_site(services, site_id)
        manager = _svc(services, "session_manager")
        if request.method == "POST":
            value = (await _json_body(request)).get("cookie_str", "")
            if not isinstance(value, str) or not value.strip():
                raise APIError(400, "INVALID_REQUEST", "cookie_str不能为空")
            manager.save_cookie_string(site_id, value)
        else:
            manager.clear_cookie_string(site_id)
        _purge_site_catalogs(services, site_id)
        return web.json_response({"cookie_status": manager.get_cookie_status(site_id)})

    async def login(request: web.Request) -> web.Response:
        site_id, action = request.match_info["site_id"], request.match_info["action"]
        _require_site(services, site_id)
        manager = _svc(services, "session_manager")
        method = {"start": "start_login", "complete": "complete_login", "cancel": "cancel_login"}.get(action)
        if method is None:
            raise APIError(404, "NOT_FOUND", "登录操作不存在")
        manager_result = getattr(manager, method)(site_id)
        if action == "complete":
            _purge_site_catalogs(services, site_id)
        hub = _svc(services, "event_hub")
        if hub:
            hub.publish({"type": "sites.updated", "data": [_site_dict(services, info) for info in _site_infos(services)]})
        return web.json_response({"ok": bool(manager_result is not False), "status": manager.get_cookie_status(site_id)})

    async def site_speed(request: web.Request) -> web.Response:
        site_id = request.match_info["site_id"]
        _require_site(services, site_id)
        body = await _json_body(request)
        raw = body.get("duration_ms", body.get("ms"))
        try:
            duration = float(raw)
        except (TypeError, ValueError) as exc:
            raise APIError(400, "INVALID_REQUEST", "duration_ms必须是数字") from exc
        store = _svc(services, "speed_store")
        if store is None:
            return web.json_response({"ok": True, "site_id": site_id, "speed_ms": None, "speed_samples": 0})
        try:
            summary = store.record(site_id, duration)
        except ValueError as exc:
            raise APIError(400, "INVALID_REQUEST", "测速结果超出范围") from exc
        return web.json_response(dict({"ok": True}, **summary))

    async def health_check_status(request: web.Request) -> web.Response:
        return web.json_response(health_progress_snapshot())

    async def health_check(request: web.Request) -> web.Response:
        body = await _json_body(request)
        site_id = body.get("site_id")
        if site_id:
            _require_site(services, site_id)
        checker, store, hub = _svc(services, "health_checker"), _svc(services, "health_store"), _svc(services, "event_hub")
        infos = _site_infos(services)
        names = {info.site_id: (info.name or info.site_id) for info in infos}
        all_ids = [info.site_id for info in infos]
        targets = [site_id] if site_id else list(all_ids)
        config_store = _svc(services, "config_store")
        try:
            settings = config_store.load() if config_store else {}
            threads = int(settings.get("health_check_threads", 2) or 2)
        except (OSError, ValueError, TypeError):
            threads = 2
        threads = max(1, min(8, threads, max(1, len(targets))))

        with health_progress_lock:
            if health_progress["running"]:
                return web.json_response({"accepted": True, "running": True, "progress": health_progress_snapshot()}, status=202)
            health_progress.update({
                "running": True, "mode": "single" if site_id else "all", "site_id": site_id,
                "total": len(targets), "completed": 0,
                "current_site": targets[0] if targets else None,
                "current_site_name": names.get(targets[0], targets[0]) if targets else None,
                "current_step": "preparing", "started_ms": int(time.time() * 1000),
                "finished_ms": None, "results": {}, "errors": [], "interrupted": False,
            })

        def emit_progress():
            persist_health_progress()
            if hub:
                hub.publish({"type": "health.progress", "data": health_progress_snapshot()})

        def check_one(current_id):
            def on_step(step_site, step, _target=current_id):
                with health_progress_lock:
                    health_progress["current_site"] = step_site or _target
                    health_progress["current_site_name"] = names.get(step_site or _target, step_site or _target)
                    health_progress["current_step"] = step
                emit_progress()

            try:
                try:
                    result = checker.check_site(current_id, persist=True, progress_cb=on_step)
                except TypeError as exc:
                    if "progress_cb" not in str(exc):
                        raise
                    result = checker.check_site(current_id, persist=True)
                status_value = getattr(result, "status", None)
                if status_value is None and isinstance(result, dict):
                    status_value = result.get("status")
                if status_value is None and store is not None:
                    item = store.get(current_id)
                    status_value = getattr(item, "status", None) if not isinstance(item, dict) else item.get("status")
                speed_store = _svc(services, "speed_store")
                if speed_store is not None and result is not None:
                    try:
                        checks = getattr(result, "checks", None)
                        if checks is None and isinstance(result, dict):
                            checks = result.get("checks")
                        durations = []
                        executed = 0
                        for check in checks or []:
                            skipped = check.get("skipped") if isinstance(check, dict) else getattr(check, "skipped", False)
                            if skipped:
                                continue
                            executed += 1
                            value = check.get("duration_ms", 0) if isinstance(check, dict) else getattr(check, "duration_ms", 0)
                            if isinstance(value, (int, float)) and value > 0:
                                durations.append(float(value))
                        if durations:
                            speed_store.record(current_id, sum(durations) / len(durations))
                        elif executed:
                            total_ms = result.get("duration_ms", 0) if isinstance(result, dict) else getattr(result, "duration_ms", 0)
                            if isinstance(total_ms, (int, float)) and total_ms > 0:
                                speed_store.record(current_id, float(total_ms) / executed)
                    except (ValueError, TypeError, OSError):
                        pass
                return current_id, status_value or "unverified", None
            except Exception as exc:  # noqa: BROAD_EXCEPT_OK
                return current_id, "error", "%s: %s" % (names.get(current_id, current_id), exc)

        def run() -> None:
            try:
                emit_progress()
                if threads <= 1:
                    for current_id in targets:
                        with health_progress_lock:
                            health_progress["current_site"] = current_id
                            health_progress["current_site_name"] = names.get(current_id, current_id)
                            health_progress["current_step"] = "preparing"
                        emit_progress()
                        sid, status_value, error = check_one(current_id)
                        with health_progress_lock:
                            health_progress["results"][sid] = status_value
                            if error:
                                health_progress.setdefault("errors", []).append(error)
                            health_progress["completed"] = int(health_progress.get("completed") or 0) + 1
                            health_progress["current_step"] = "done"
                        emit_progress()
                        if hub and store is not None:
                            try:
                                hub.publish({"type": "health.updated", "data": {"sites": store.to_dict()}})
                            except Exception:
                                pass
                else:
                    with ThreadPoolExecutor(max_workers=threads) as executor:
                        futures = [executor.submit(check_one, current_id) for current_id in targets]
                        for future in as_completed(futures):
                            try:
                                sid, status_value, error = future.result()
                            except Exception:
                                continue
                            with health_progress_lock:
                                health_progress["results"][sid] = status_value
                                if error:
                                    health_progress.setdefault("errors", []).append(error)
                                health_progress["completed"] = int(health_progress.get("completed") or 0) + 1
                                health_progress["current_site"] = sid
                                health_progress["current_site_name"] = names.get(sid, sid)
                                health_progress["current_step"] = "done"
                            emit_progress()
                            if hub and store is not None:
                                try:
                                    hub.publish({"type": "health.updated", "data": {"sites": store.to_dict()}})
                                except Exception:
                                    pass
            finally:
                with health_progress_lock:
                    health_progress.update({
                        "running": False, "current_site": None, "current_site_name": None,
                        "current_step": None, "finished_ms": int(time.time() * 1000),
                    })
                emit_progress()
                if hub:
                    hub.publish({"type": "health.updated", "data": {"sites": store.to_dict() if store is not None else {}}})

        runner = _svc(services, "background_runner")
        if runner:
            runner(run)
        else:
            threading.Thread(target=run, daemon=True).start()
        return web.json_response({"accepted": True, "running": True, "progress": health_progress_snapshot()}, status=202)

    async def update_daily(request: web.Request) -> web.Response:
        config_store = _svc(services, "config_store")
        try:
            settings = config_store.load() if config_store else {}
        except (OSError, ValueError):
            settings = {}
        manifest_url = str(settings.get("update_manifest_url") or "").strip()
        if not manifest_url:
            fallback = updater.summarize_update({}, APP_VERSION)
            fallback.update({"configured": False, "from_cache": False})
            return web.json_response(fallback)
        force = str(request.query.get("refresh") or "").strip().lower() in ("1", "true", "yes")
        data_dir_value = _svc(services, "data_dir") or paths.data_dir()
        state_path = Path(data_dir_value) / "update_state.json"

        def work():
            return updater.daily_update_check(manifest_url, state_path, APP_VERSION, force=force)

        loop = asyncio.get_event_loop()
        try:
            info = await loop.run_in_executor(None, work)
        except ValueError as exc:
            # Daily background checks must not surface as HTTP errors (offline / GitHub blocked):
            # fall back to local built-in distribution links and let Settings manual checks report errors.
            fallback = updater.summarize_update({}, APP_VERSION)
            fallback.update({"configured": True, "error": str(exc), "from_cache": False})
            return web.json_response(fallback)
        info["configured"] = True
        return web.json_response(info)

    async def update_check(request: web.Request) -> web.Response:
        body = await _json_body(request)
        config_store = _svc(services, "config_store")
        try:
            settings = config_store.load() if config_store else {}
        except (OSError, ValueError):
            settings = {}
        manifest_url = str(body.get("manifest_url") or settings.get("update_manifest_url") or "").strip()
        if not manifest_url:
            raise APIError(400, "NO_UPDATE_URL", "请先在设置中填写热更新清单地址（update_manifest_url）")
        loop = asyncio.get_event_loop()
        try:
            info = await loop.run_in_executor(None, updater.check_for_update, manifest_url, APP_VERSION)
        except ValueError as exc:
            raise APIError(400, "UPDATE_CHECK_FAILED", str(exc)) from exc
        return web.json_response(info)

    async def update_apply(request: web.Request) -> web.Response:
        body = await _json_body(request)
        config_store = _svc(services, "config_store")
        try:
            settings = config_store.load() if config_store else {}
        except (OSError, ValueError):
            settings = {}
        manifest_url = str(body.get("manifest_url") or settings.get("update_manifest_url") or "").strip()
        if not manifest_url:
            raise APIError(400, "NO_UPDATE_URL", "请先在设置中填写热更新清单地址（update_manifest_url）")
        registry = _svc(services, "registry")
        sites_dir_value = _svc(services, "sites_dir", getattr(registry, "sites_dir", ""))
        data_dir_value = _svc(services, "data_dir") or paths.data_dir()
        backup_root = Path(data_dir_value) / "updates" / "backup"
        loop = asyncio.get_event_loop()

        def work():
            return updater.apply_hot_update(manifest_url, str(sites_dir_value), str(static_root), backup_root=backup_root, current_version=APP_VERSION)

        try:
            result = await loop.run_in_executor(None, work)
        except ValueError as exc:
            raise APIError(400, "UPDATE_FAILED", str(exc)) from exc
        before_ids = [item.site_id for item in registry.get_all_infos()] if registry else []
        if registry:
            try:
                registry.refresh()
            except (OSError, ValueError):
                pass
        after_ids = [item.site_id for item in registry.get_all_infos()] if registry else []
        session_manager = _svc(services, "session_manager")
        if session_manager and hasattr(session_manager, "close"):
            for target_id in sorted(set(before_ids + after_ids)):
                try:
                    session_manager.close(target_id)
                except (KeyError, SiteError, Exception):
                    pass
        hub = _svc(services, "event_hub")
        if hub:
            hub.publish({"type": "sites.updated", "data": [_site_dict(services, item) for item in _site_infos(services)]})
        result["ok"] = True
        result["sites_count"] = len(_site_infos(services))
        result["reload_ui"] = bool(result.get("web_files"))
        return web.json_response(result)

    async def pick_folder(request: web.Request) -> web.Response:
        picker = _svc(services, "folder_picker")
        if picker:
            return web.json_response({"path": _normalize_picked_folder(picker())})
        if sys.platform != "win32":
            raise APIError(501, "NOT_SUPPORTED", "当前平台不支持选择目录")
        initial = ""
        try:
            body = await request.json()
            if isinstance(body, dict):
                initial = str(body.get("initial") or "").strip()
        except Exception:
            initial = ""
        if not initial:
            store = _svc(services, "config_store")
            if store is not None:
                try:
                    initial = str((store.load() or {}).get("download_path") or "").strip()
                except (OSError, ValueError, TypeError):
                    initial = ""
        script = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
            "$d.Description = '选择下载目录'; "
            "$d.ShowNewFolderButton = $true; "
            "$initial = $env:COMIC_PICK_INITIAL; "
            "if ($initial -and (Test-Path -LiteralPath $initial -PathType Container)) { $d.SelectedPath = $initial }; "
            "if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { [Console]::Out.Write($d.SelectedPath) }"
        )
        command = ["powershell", "-NoProfile", "-STA", "-Command", script]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        env = dict(os.environ)
        env["COMIC_PICK_INITIAL"] = initial
        completed = subprocess.run(command, capture_output=True, timeout=300, creationflags=flags, env=env)
        path = _normalize_picked_folder(_command_text(completed.stdout))
        if completed.returncode != 0 and not path:
            detail = _command_text(completed.stderr).strip()
            LOGGER.warning("folder picker failed: %s", detail[:300])
            raise APIError(500, "PICKER_FAILED", "选择目录失败")
        return web.json_response({"path": path})

    async def clear_cache(request: web.Request) -> web.Response:
        media_cache = _svc(services, "media_cache")
        catalog_store = _svc(services, "catalog_store")
        media_bytes_before = 0
        if media_cache is not None and hasattr(media_cache, "total_bytes"):
            try:
                media_bytes_before = int(media_cache.total_bytes() or 0)
            except (TypeError, ValueError, OSError):
                media_bytes_before = 0
        catalog_entries = _cache_file_count(getattr(catalog_store, "root", None))
        try:
            if media_cache is not None and hasattr(media_cache, "clear"):
                media_cache.clear()
            if catalog_store is not None and hasattr(catalog_store, "clear"):
                catalog_store.clear()
        except (OSError, RuntimeError, ValueError) as exc:
            raise APIError(500, "CLEAR_CACHE_FAILED", "清除缓存失败: %s" % exc) from exc
        media_bytes_after = 0
        if media_cache is not None and hasattr(media_cache, "total_bytes"):
            try:
                media_bytes_after = int(media_cache.total_bytes() or 0)
            except (TypeError, ValueError, OSError):
                media_bytes_after = 0
        return web.json_response({
            "ok": True,
            "media_bytes": max(0, media_bytes_before - media_bytes_after),
            "catalog_entries": catalog_entries,
        })

    async def open_external(request: web.Request) -> web.Response:
        body = await _json_body(request)
        site_id = str(body.get("site_id", "")).strip()
        target_url = str(body.get("url", "")).strip()
        info = _require_site(services, site_id)
        if not _external_url_allowed(getattr(info, "url", "") or "", target_url):
            raise APIError(400, "INVALID_URL", "只允许用系统浏览器打开该站点的 http/https 链接")
        opener = _svc(services, "external_opener") or webbrowser.open
        await _maybe_await(opener(target_url))
        return web.json_response({"ok": True, "url": target_url})

    async def media(request: web.Request) -> web.Response:
        media_id = request.match_info["media_id"]
        if not _MEDIA_RE.fullmatch(media_id):
            raise APIError(400, "INVALID_MEDIA", "媒体标识格式无效")
        result = await _svc(services, "image_service").fetch(media_id)
        data, content_type, ext = result[0], result[1], result[2]
        etag = '"%s.%s"' % (media_id, ext)
        headers = {"Cache-Control": "public, max-age=31536000, immutable", "ETag": etag}
        if request.headers.get("If-None-Match") == etag:
            return web.Response(status=304, headers=headers)
        return web.Response(body=data, content_type=content_type.split(";", 1)[0], headers=headers)

    async def events(request: web.Request) -> web.StreamResponse:
        hub, manager = _svc(services, "event_hub"), _svc(services, "job_manager")
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)
        loop = asyncio.get_event_loop()
        queue = hub.subscribe(loop=loop)
        infos = [_site_dict(services, info) for info in _site_infos(services)]
        await ws.send_json({"type": "snapshot", "data": {"jobs": [_job_dict(item) for item in manager.list()], "sites": infos}})
        try:
            while not ws.closed:
                read_task = asyncio.ensure_future(ws.receive())
                event_task = asyncio.ensure_future(queue.get())
                done, pending = await asyncio.wait((read_task, event_task), return_when=asyncio.FIRST_COMPLETED)
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                result = done.pop().result()
                if isinstance(result, dict):
                    await ws.send_json(result)
                elif result.type in (web.WSMsgType.CLOSE, web.WSMsgType.CLOSED, web.WSMsgType.ERROR):
                    break
        finally:
            hub.unsubscribe(queue)
        return ws

    app.router.add_get("/", index)
    app.router.add_get("/assets/{tail:.*}", assets)
    app.router.add_get(r"/{icon:(?:favicon\.ico|favicon\.png|apple-touch-icon\.png|icon-192\.png|icon-256\.png|icon-512\.png|reward_qrcode\.png)}", site_icon)
    app.router.add_get("/api/health", health)
    app.router.add_get("/api/sites", sites)
    app.router.add_post("/api/sites/refresh", refresh_sites)
    app.router.add_post("/api/sites/upload", upload_sites)
    app.router.add_post("/api/sites/open-dir", open_dir)
    app.router.add_delete("/api/sites/{site_id}", delete_site)
    app.router.add_get("/api/sites/{site_id}/home", home)
    app.router.add_post("/api/sites/{site_id}/speed", site_speed)
    app.router.add_get("/api/sites/{site_id}/search", search)
    app.router.add_get("/api/sites/{site_id}/comics/{comic_ref}", comic)
    app.router.add_get("/api/sites/{site_id}/comics/{comic_ref}/chapters/{chapter_ref}/images", chapter_images)
    app.router.add_post("/api/jobs", create_job)
    app.router.add_get("/api/jobs", jobs)
    app.router.add_delete("/api/jobs/history", clear_job_history)
    app.router.add_get("/api/jobs/{job_id}", job)
    app.router.add_delete("/api/jobs/{job_id}", delete_job)
    app.router.add_post("/api/jobs/{job_id}/open-folder", open_job_folder)
    app.router.add_post("/api/jobs/{job_id}/open-log", open_job_log)
    app.router.add_get("/api/ai/schema", ai_schema)
    app.router.add_get("/api/ai/overview", ai_overview)
    app.router.add_get("/api/ai/sites/{site_id}/categories", ai_categories)
    app.router.add_get("/api/ai/sites/{site_id}/categories/{category_id}", ai_category_feed)
    app.router.add_get("/api/ai/jobs/{job_id}/log", ai_job_log)
    app.router.add_post("/api/ai/browser/inspect", ai_browser_inspect)
    app.router.add_post("/api/jobs/{job_id}/{action}", job_action)
    app.router.add_get("/api/settings", settings)
    app.router.add_put("/api/settings", settings)
    app.router.add_get("/api/browser/status", browser_status)
    app.router.add_post("/api/sites/{site_id}/cookie", cookie)
    app.router.add_delete("/api/sites/{site_id}/cookie", cookie)
    app.router.add_post("/api/sites/{site_id}/login/{action}", login)
    app.router.add_post("/api/health/check", health_check)
    app.router.add_get("/api/health/check/status", health_check_status)
    app.router.add_post("/api/system/pick-folder", pick_folder)
    app.router.add_post("/api/system/clear-cache", clear_cache)
    app.router.add_post("/api/system/open-external", open_external)
    app.router.add_get("/api/update/daily", update_daily)
    app.router.add_post("/api/update/check", update_check)
    app.router.add_post("/api/update/apply", update_apply)
    app.router.add_get("/api/media/{media_id}", media)
    app.router.add_get("/api/events", events)
    app.router.add_get("/{tail:.*}", spa_fallback)
    return app
