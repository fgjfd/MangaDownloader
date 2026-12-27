"""Atomic, backward-compatible application settings storage."""
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional

from config import BROWSER_PATHS
from server.paths import app_dir

LOGGER = logging.getLogger(__name__)
DEFAULT_UPDATE_MANIFEST_URL = "https://raw.githubusercontent.com/fgjfd/MangaDownloader/main/update.json"
DEFAULTS = {
    "max_tabs": 5, "download_threads": 3, "download_mode": "coroutine",
    "first_timeout": 8, "retry_timeout": 15, "browser_type": "edge",
    "browser_mode": "headless", "browser_path": BROWSER_PATHS["edge"],
    "create_zip": False, "image_name_padding": 3, "chapter_folder_naming": "number",
    "window_size": "large", "download_path": "", "cookies_dir": "cookies",
    "theme": "system", "media_cache_max_mb": 512, "window_host": "auto",
    "health_check_threads": 2, "update_manifest_url": DEFAULT_UPDATE_MANIFEST_URL,
    "image_proxy_concurrency": 8, "max_concurrent_jobs": 2, "show_images": "on",
    "browser_parallel_downloads": 1,
}
INT_FIELDS = {"max_tabs", "download_threads", "first_timeout", "retry_timeout", "image_name_padding", "media_cache_max_mb", "health_check_threads", "image_proxy_concurrency", "max_concurrent_jobs", "browser_parallel_downloads"}
ENUMS = {
    "download_mode": ("coroutine", "thread_only"), "browser_type": ("edge", "chrome"),
    "browser_mode": ("headed", "headless"), "chapter_folder_naming": ("number", "title", "title_only"),
    "window_size": ("large", "medium", "small"), "theme": ("system", "light", "dark"),
    "window_host": ("auto", "webview", "app"),
    "show_images": ("off", "on"),
}


def _coerce(value: Any, key: str) -> Any:
    if key in INT_FIELDS:
        if isinstance(value, bool):
            raise ValueError("boolean is not an integer setting")
        return int(value)
    if key == "create_zip":
        return bool(value)
    if key == "update_manifest_url":
        if not isinstance(value, str):
            raise ValueError("update_manifest_url must be a string")
        return value.strip()
    return value


class ConfigStore:
    """Read and atomically update the root config.json file."""

    def __init__(self, root: Optional[str] = None) -> None:
        self.root = Path(root).resolve() if root else app_dir()
        self.path = self.root / "config.json"

    def load(self) -> Dict[str, Any]:
        """Load settings, preserving unknown legacy keys and normalizing known keys."""
        values: Dict[str, Any] = dict(DEFAULTS)
        try:
            with self.path.open("r", encoding="utf-8-sig") as handle:
                raw = json.load(handle)
            if isinstance(raw, dict):
                values.update(raw)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            LOGGER.warning("Could not load config.json: %s", exc)
        for key in DEFAULTS:
            try:
                values[key] = self._validated_value(values.get(key), key)
            except (TypeError, ValueError):
                LOGGER.warning("Invalid setting %s; using default", key)
                values[key] = DEFAULTS[key]
        return values

    def _validated_value(self, value: Any, key: str) -> Any:
        value = _coerce(value, key)
        if key in ENUMS and value not in ENUMS[key]:
            raise ValueError("invalid enum")
        if key in INT_FIELDS and (value < 0 or (key in ("max_tabs", "download_threads", "media_cache_max_mb", "health_check_threads", "image_proxy_concurrency", "max_concurrent_jobs") and value == 0)):
            raise ValueError("invalid range")
        if key == "health_check_threads" and value > 8:
            raise ValueError("invalid range")
        if key == "image_proxy_concurrency" and value > 16:
            raise ValueError("invalid range")
        if key == "max_concurrent_jobs" and value > 8:
            raise ValueError("invalid range")
        if key == "browser_parallel_downloads" and value not in (1, 2):
            # 浏览器渲染下载最多同时用 2 个独立浏览器（再多内存/站点限流风险高）
            raise ValueError("invalid range")
        if key == "download_threads" and value > 3:
            # 下载线程上限 3：过高并发容易被站点限流/封 IP
            raise ValueError("invalid range")
        return value

    def save(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        """Merge validated settings and atomically replace config.json."""
        current = self.load()
        merged = dict(current)
        for key, value in patch.items():
            if key not in DEFAULTS:
                merged[key] = value
                continue
            try:
                merged[key] = self._validated_value(value, key)
            except (TypeError, ValueError):
                LOGGER.warning("Invalid setting %s; using default", key)
                merged[key] = DEFAULTS[key]
        self.root.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix="config.", suffix=".tmp", dir=str(self.root))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(merged, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, str(self.path))
        except OSError:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
        return merged
