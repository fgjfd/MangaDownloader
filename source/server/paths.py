"""Filesystem locations used by the backend."""
import os
import sys
from pathlib import Path
from typing import Optional, Union

PathLike = Union[str, Path]


def app_dir(override: Optional[PathLike] = None) -> Path:
    """Return the executable directory when frozen, otherwise the repository root."""
    if override is not None:
        return Path(override).resolve()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def resource_dir(override: Optional[PathLike] = None) -> Path:
    """Return the bundled resource directory."""
    if override is not None:
        return Path(override).resolve()
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", app_dir()))
    return app_dir()


def sites_dir(override: Optional[PathLike] = None) -> Path:
    """Return the site plugin directory.

    When frozen, prefer the user-manageable ``sites_data`` folder next to the
    executable (so plugins can be added/removed in the installed app), falling
    back to the bundled resource copy when it does not exist.
    """
    if override is not None:
        return Path(override).resolve()
    if getattr(sys, "frozen", False):
        adjacent = app_dir() / "sites_data"
        if adjacent.is_dir():
            return adjacent
    return resource_dir() / "sites_data"


def web_dist_dir(override: Optional[PathLike] = None) -> Path:
    """Return the built frontend directory (hot-updatable copy beside the exe wins when frozen)."""
    if override is not None:
        return Path(override).resolve()
    if getattr(sys, "frozen", False):
        adjacent = app_dir() / "web_dist"
        if adjacent.is_dir():
            return adjacent
    return resource_dir() / "web_dist"


def data_dir(override: Optional[PathLike] = None) -> Path:
    """Return writable application data, honoring the test override environment variable."""
    selected = override or os.environ.get("COMIC_APP_DATA_DIR")
    if selected:
        return Path(selected).resolve()
    return app_dir() / "data"


def comics_dir(override: Optional[PathLike] = None) -> Path:
    """Return the default comic storage folder beside the executable/project."""
    return app_dir(override) / "漫画"


def downloads_dir(override: Optional[PathLike] = None) -> Path:
    """Backward-compatible alias for the default comic storage folder."""
    return comics_dir(override)


def cache_dir(override: Optional[PathLike] = None) -> Path:
    """Return the cache directory."""
    return data_dir(override) / "cache"


def browser_tmp_dir(override: Optional[PathLike] = None) -> Path:
    """Return the app-owned root for temporary browser profiles (never %TEMP%)."""
    return data_dir(override) / "browser_tmp"


def media_dir(override: Optional[PathLike] = None) -> Path:
    """Return the media cache directory."""
    return cache_dir(override) / "media"


def catalog_dir(override: Optional[PathLike] = None) -> Path:
    """Return the catalog snapshot directory."""
    return cache_dir(override) / "catalog"


def health_file(override: Optional[PathLike] = None) -> Path:
    """Return the persisted health report path."""
    return data_dir(override) / "site_health.json"


def cookies_dir(settings=None, override: Optional[PathLike] = None) -> Path:
    """Resolve the configured cookie directory without creating it.

    Relative paths are anchored beside the application EXE / project root so
    saved cookies survive restarts regardless of the process working directory.
    """
    configured = settings.get("cookies_dir") if hasattr(settings, "get") else None
    if configured is None and settings is not None:
        configured = getattr(settings, "cookies_dir", None)
    path = Path(configured or "cookies")
    if path.is_absolute():
        return path
    if override is not None:
        return Path(override).resolve() / path
    return app_dir() / path
