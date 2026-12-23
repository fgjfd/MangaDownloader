"""Runtime discovery and management of site crawler modules."""
import hashlib
import importlib.util
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Type

from server import paths
from server.models import SiteInfo
from server.plugin_base import SitePlugin


_FILENAME_RE = re.compile(r"^[a-z0-9][a-z0-9_]*_crawler\.py$")
_MAX_CONTENT_BYTES = 512 * 1024


def _load_crawler_from_file(file_path: Path) -> Tuple[Optional[Type[Any]], Optional[str]]:
    """Load a module without constructing its crawler or touching a browser."""
    module_key = "_site_registry_{}".format(
        hashlib.sha1(str(file_path.resolve()).encode("utf-8")).hexdigest()
    )
    try:
        spec = importlib.util.spec_from_file_location(module_key, str(file_path))
        if spec is None or spec.loader is None:
            return None, "无法创建模块加载器"
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_key] = module
        spec.loader.exec_module(module)
        for attr_name in sorted(dir(module)):
            candidate = getattr(module, attr_name)
            if (attr_name.endswith("Crawler") and isinstance(candidate, type)
                    and getattr(candidate, "SITE_NAME", "")):
                return candidate, None
        return None, "未找到带 SITE_NAME 的 *Crawler 类"
    except Exception as exc:
        return None, "{}: {}".format(type(exc).__name__, exc)
    finally:
        sys.modules.pop(module_key, None)


def _callable(cls: Type[Any], name: str) -> bool:
    return callable(getattr(cls, name, None))


def _overrides(cls: Type[Any], name: str) -> bool:
    method = getattr(cls, name, None)
    base = getattr(SitePlugin, name, None)
    return callable(method) and (not issubclass(cls, SitePlugin) or method is not base)


def _config(cls: Type[Any]) -> Dict[str, Any]:
    value = getattr(cls, "CONFIG", {})
    return value if isinstance(value, dict) else {}


def _metadata(cls: Type[Any]) -> Tuple[List[str], str]:
    config = _config(cls)
    browse = config.get("browse", {})
    browse = browse if isinstance(browse, dict) else {}
    home = _overrides(cls, "get_home_feed") or bool(browse.get("home"))
    search = (_overrides(cls, "search_comics") or bool(browse.get("search") or
              _callable(cls, "search_comic")))
    capabilities = []
    if home:
        capabilities.append("home_feed")
    if search:
        capabilities.append("search")
    if home or search:
        capabilities.append("browse")
    if getattr(cls, "BROWSER_FALLBACK", False):
        capabilities.append("browser_fallback")
    if (_callable(cls, "get_comic_detail") or _callable(cls, "list_chapters") or
            _callable(cls, "get_chapter_count")):
        capabilities.append("chapters")

    browser_render = bool(config.get("browser_render")) or config.get("render_mode") == "blob_hook"
    preview_supported = getattr(cls, "PREVIEW_SUPPORTED", True) is not False
    if _callable(cls, "get_chapter_images") and preview_supported and not browser_render:
        capabilities.append("reader_http")
    if browser_render:
        capabilities.append("download_browser")
    else:
        capabilities.append("download_http")

    explicit_home = getattr(cls, "HOME_MODE", "auto")
    if explicit_home and explicit_home != "auto":
        home_mode = str(explicit_home)
    else:
        home_mode = "recommendations" if home else "search_only"
    return capabilities, home_mode


class SiteRegistry:
    """Discover, inspect, instantiate, add, and remove site crawler plugins."""

    def __init__(self, sites_dir=None, default_sites_dir=None):
        selected = sites_dir if sites_dir is not None else default_sites_dir
        self.sites_dir = Path(selected).resolve() if selected is not None else paths.sites_dir()
        self._classes: Dict[str, Type[Any]] = {}
        self._infos: Dict[str, SiteInfo] = {}
        self.load_errors: Dict[str, str] = {}
        self.warnings: List[str] = []
        self.discover()

    def discover(self) -> List[SiteInfo]:
        self._classes = {}
        self._infos = {}
        self.load_errors = {}
        self.warnings = []
        files = sorted(self.sites_dir.glob("*_crawler.py"), key=lambda item: item.name)
        names_seen: Dict[str, str] = {}
        for file_path in files:
            site_id = file_path.stem
            cls, error = _load_crawler_from_file(file_path)
            if error is not None or cls is None:
                message = error or "加载失败"
                self.load_errors[site_id] = message
                self._infos[site_id] = SiteInfo(site_id=site_id, file_path=str(file_path), load_error=message)
                continue
            name = str(getattr(cls, "SITE_NAME", ""))
            if name in names_seen:
                warning = "站点名称 {!r} 重复，保留 {}，忽略 {}".format(
                    name, names_seen[name], file_path.name)
                self.warnings.append(warning)
                continue
            names_seen[name] = file_path.name
            config = _config(cls)
            capabilities, home_mode = _metadata(cls)
            supports_cookie = cls.__dict__.get(
                "SUPPORTS_COOKIE_INPUT", getattr(cls, "REQUIRES_LOGIN", False))
            info = SiteInfo(
                site_id=site_id,
                name=name,
                url=str(getattr(cls, "SITE_URL", "")),
                file_path=str(file_path),
                requires_login=bool(getattr(cls, "REQUIRES_LOGIN", False)),
                supports_cookie=bool(supports_cookie),
                login_note=str(getattr(cls, "LOGIN_NOTE", "") or ""),
                needs_browser=bool(getattr(cls, "NEEDS_BROWSER", True)),
                home_mode=home_mode,
                capabilities=capabilities,
            )
            self._classes[site_id] = cls
            self._infos[site_id] = info
        return self.get_all_infos()

    def refresh(self) -> List[SiteInfo]:
        return self.discover()

    def get_info(self, site_id: str) -> SiteInfo:
        if site_id not in self._infos or site_id not in self._classes:
            raise KeyError(site_id)
        return self._infos[site_id]

    def get_class(self, site_id: str) -> Type[Any]:
        if site_id not in self._classes:
            raise KeyError(site_id)
        return self._classes[site_id]

    def create_plugin(self, site_id: str, ctx: Any) -> Any:
        cls = self.get_class(site_id)
        plugin = cls(ctx)
        if issubclass(cls, SitePlugin):
            return plugin
        from server.legacy_adapter import LegacySiteAdapter
        return LegacySiteAdapter(plugin, ctx=ctx, config=_config(cls))

    def get_all_infos(self) -> List[SiteInfo]:
        return [self._infos[key] for key in sorted(self._infos)]

    def add_site_content(self, filename: str, content: str) -> str:
        if not isinstance(filename, str) or _FILENAME_RE.fullmatch(filename) is None:
            raise ValueError("非法站点文件名")
        if not isinstance(content, str):
            raise ValueError("站点内容必须是字符串")
        if len(content.encode("utf-8")) > _MAX_CONTENT_BYTES:
            raise ValueError("站点文件超过 512KB")
        self.sites_dir.mkdir(parents=True, exist_ok=True)
        target = self.sites_dir / filename
        temp = self.sites_dir / ("." + filename + ".tmp.py")
        temp.write_text(content, encoding="utf-8")
        try:
            cls, error = _load_crawler_from_file(temp)
            if cls is None:
                raise ValueError(error or "站点插件无效")
            new_name = str(getattr(cls, "SITE_NAME", ""))
            if not new_name:
                raise ValueError("站点插件缺少 SITE_NAME")
            for info in self.get_all_infos():
                if info.name == new_name:
                    raise ValueError("站点名称已存在: {}".format(new_name))
            os.replace(str(temp), str(target))
        finally:
            if temp.exists():
                temp.unlink()
        self.refresh()
        return new_name

    def remove_site(self, site_id: str) -> bool:
        if not isinstance(site_id, str) or Path(site_id).name != site_id:
            raise ValueError("非法站点标识")
        target = (self.sites_dir / (site_id + ".py")).resolve()
        root = self.sites_dir.resolve()
        if root not in target.parents or target.name != site_id + ".py":
            raise ValueError("非法站点路径")
        if not target.is_file():
            raise ValueError("站点不存在: {}".format(site_id))
        target.unlink()
        cache = self.sites_dir / "__pycache__"
        if cache.is_dir():
            for pyc in cache.glob(site_id + "*.pyc"):
                pyc.unlink()
        self.refresh()
        return True
