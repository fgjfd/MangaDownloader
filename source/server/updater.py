# -*- coding: utf-8 -*-
"""Update helpers: GitHub-hosted manifest check + optional legacy hot update.

Manifest JSON format (GitHub raw URL saved in settings ``update_manifest_url``)::

    {
      "version": "1.4.1",
      "notes": "what changed",
      "download_url": "https://example.com/app-full.zip",
      "download_label": "Download full package",
      "target_dir": "extract over the old app folder",
      "delete_files": ["sites_data", "web_dist"],
      "keep_files": ["cookies", "config.json", "data"],
      "resources_url": "https://example.com/resources.zip",
      "resources_notes": "optional resources note",
      "plugins_zip": "https://example.com/plugins-1.4.1.zip",
      "plugins_sha256": "...",
      "web_zip": "https://example.com/web-1.4.1.zip",
      "web_sha256": "...",
      "full_zip": "https://example.com/通用漫画下载器-1.4.1.zip"
    }

Large releases are installed by downloading the full package and reinstalling;
``download_url`` is optional in the manifest because the desktop client reads
its editable distribution links from ``download_links.json`` next to the EXE
(or the repository root when running from source); no netdisk URL is compiled
into the source code.  Legacy ``plugins_zip``/``web_zip`` are still applied in
place only when explicitly requested; the EXE is never overwritten while
running.  ``daily_update_check`` caches the manifest summary for 24 hours so the
desktop app checks at most once a day.
"""
import base64
import hashlib
import io
import json
import os
import re
import tempfile
import threading
import time
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import urljoin, urlparse

import requests

from server.paths import app_dir
from server.version import APP_VERSION

MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024
MAX_EXTRACT_BYTES = 200 * 1024 * 1024
CRAWLER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]*_crawler\.py$")
UPDATE_CHECK_INTERVAL = 24 * 60 * 60
_DAILY_LOCK = threading.Lock()

# Public source code carries no netdisk links. Editable links live in
# ``download_links.json`` beside the EXE (see ``load_distribution_links``);
# tests and custom deployments may override the path with this env var.
LINKS_FILENAME = "download_links.json"
LINKS_ENV_VAR = "COMIC_DOWNLOAD_LINKS_FILE"
DEFAULT_DOWNLOAD_URL = ""
DEFAULT_RESOURCES_URL = ""
DEFAULT_DOWNLOAD_LABEL = "下载完整版"
DEFAULT_RESOURCES_LABEL = "获取站点资源"
DEFAULT_TARGET_DIR = "下载并解压到原软件文件夹，覆盖旧文件（与 通用漫画下载器.exe 同级）；覆盖前请先退出正在运行的软件。"
DEFAULT_DELETE_FILES = ["通用漫画下载器.exe（旧版会被新版覆盖）", "sites_data/", "web_dist/", "exe-self-test-win10.json"]
DEFAULT_KEEP_FILES = ["cookies/", "config.json", "data/", "下载目录"]
DEFAULT_RESOURCES_NOTES = "站点资源与完整程序由应用内分发渠道提供；下载后请按说明覆盖安装，并保留 cookies、config.json 与 data 目录。"


def _version_tuple(value):
    parts = []
    for token in str(value or "").strip().lstrip("vV").split("."):
        match = re.match(r"(\d+)", token)
        if match:
            parts.append(int(match.group(1)))
    return tuple(parts) or (0,)


def compare_versions(left, right):
    a, b = _version_tuple(left), _version_tuple(right)
    length = max(len(a), len(b))
    a = a + (0,) * (length - len(a))
    b = b + (0,) * (length - len(b))
    return (a > b) - (a < b)


def _request_bytes(url, timeout=20):
    if not isinstance(url, str) or not url.lower().startswith(("http://", "https://")):
        raise ValueError("更新地址必须是 http/https URL")
    response = requests.get(url, timeout=timeout, headers={
        "User-Agent": "comic-downloader-updater",
        "Accept": "application/vnd.github+json, application/json, */*",
    })
    if response.status_code != 200:
        raise ValueError("更新下载失败：HTTP %s" % response.status_code)
    content = response.content
    if len(content) > MAX_DOWNLOAD_BYTES:
        raise ValueError("更新包过大")
    return content


def _manifest_fallback_urls(manifest_url):
    parsed = urlparse(manifest_url)
    host = (parsed.hostname or "").lower()
    parts = [part for part in parsed.path.split("/") if part]
    owner = repo = branch = ""
    rest = []
    if host == "raw.githubusercontent.com" and len(parts) >= 3:
        owner, repo, branch, rest = parts[0], parts[1], parts[2], parts[3:]
    elif host == "github.com" and len(parts) >= 4 and parts[2] in ("raw", "blob"):
        owner, repo, branch, rest = parts[0], parts[1], parts[3], parts[4:]
    if not owner or not repo or not branch or not rest:
        return []
    path = "/".join(rest)
    return [
        "https://api.github.com/repos/%s/%s/contents/%s?ref=%s" % (owner, repo, path, branch),
        "https://fastly.jsdelivr.net/gh/%s/%s@%s/%s" % (owner, repo, branch, path),
    ]


def _parse_manifest(content):
    if isinstance(content, bytes):
        content = content.decode("utf-8", errors="replace")
    try:
        data = json.loads(content)
    except ValueError as exc:
        raise ValueError("更新清单不是有效 JSON") from exc
    if isinstance(data, dict) and data.get("encoding") == "base64" and isinstance(data.get("content"), str):
        try:
            decoded = base64.b64decode(data["content"]).decode("utf-8", errors="replace")
            data = json.loads(decoded)
        except Exception as exc:
            raise ValueError("更新清单不是有效 JSON") from exc
    if not isinstance(data, dict):
        raise ValueError("更新清单格式无效")
    return data


def _resolve_manifest_urls(data, manifest_url):
    for key in ("plugins_zip", "plugins_url", "web_zip", "web_url", "full_zip", "exe_url", "url",
                "download_url", "quark_url", "pan_url", "resources_url"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            data[key] = urljoin(manifest_url, value.strip())
    return data


def fetch_manifest(manifest_url, fetcher=None):
    if not isinstance(manifest_url, str) or not manifest_url.lower().startswith(("http://", "https://")):
        raise ValueError("更新清单地址必须是 http/https URL")
    if fetcher is not None:
        try:
            content = fetcher(manifest_url)
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError("获取更新清单失败：%s" % exc) from exc
        try:
            return _resolve_manifest_urls(_parse_manifest(content), manifest_url)
        except ValueError:
            raise
    last_error = None
    candidates = [manifest_url] + _manifest_fallback_urls(manifest_url)
    if len(candidates) > 1:
        # GitHub Raw endpoints are commonly reset in some networks; try the
        # API/mirror first and keep the original URL as the final fallback.
        candidates = candidates[1:] + [candidates[0]]
    for candidate in candidates:
        try:
            content = _request_bytes(candidate)
            return _resolve_manifest_urls(_parse_manifest(content), candidate)
        except Exception as exc:
            last_error = exc
    raise ValueError("检查更新失败，请检查网络后重试") from last_error


def _string_list(value):
    if value is None:
        return []
    if isinstance(value, str):
        items = [part.strip() for part in re.split(r"[\n,，;；]+", value)]
    elif isinstance(value, (list, tuple)):
        items = [str(part).strip() for part in value if part is not None]
    else:
        items = [str(value).strip()]
    return [item for item in items if item]


def distribution_links_path():
    """Return the editable distribution-links file path."""
    override = os.environ.get(LINKS_ENV_VAR, "").strip()
    if override:
        return Path(override)
    return app_dir() / LINKS_FILENAME


def _clean_link(value):
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if value.lower().startswith(("http://", "https://")):
        return value
    return ""


def load_distribution_links(path=None):
    """Load editable distribution links from a JSON file (or a plain URL text file).

    Missing or invalid files simply yield no links; public source code never
    embeds a netdisk URL.  A JSON file may contain ``download_url``,
    ``resources_url``, ``download_label`` and ``resources_label``.
    """
    target = Path(path) if path is not None else distribution_links_path()
    try:
        raw = target.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return {}
    if not raw:
        return {}
    if raw.lower().startswith(("http://", "https://")):
        url = _clean_link(raw.splitlines()[0])
        return {"download_url": url, "resources_url": url} if url else {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    download_url = _clean_link(data.get("download_url") or data.get("url"))
    resources_url = _clean_link(data.get("resources_url"))
    result = {}
    if download_url:
        result["download_url"] = download_url
    if resources_url:
        result["resources_url"] = resources_url
    elif download_url:
        result["resources_url"] = download_url
    for key in ("download_label", "resources_label"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            result[key] = value.strip()
    return result


def _overlay_distribution_links(summary, previous_links, current_links):
    """Refresh cached file-based links after the user edits download_links.json.

    ``previous_links=None`` means the cache predates external link storage, so
    the current file links replace the legacy cached links unconditionally.
    """
    current_links = current_links if isinstance(current_links, dict) else {}
    new_download = _clean_link(current_links.get("download_url") or current_links.get("url"))
    new_resources = _clean_link(current_links.get("resources_url")) or new_download
    new_label = current_links.get("download_label") or DEFAULT_DOWNLOAD_LABEL
    new_resources_label = current_links.get("resources_label") or DEFAULT_RESOURCES_LABEL
    if previous_links is None:
        summary["download_url"] = new_download
        summary["full_url"] = new_download
        summary["resources_url"] = new_resources
        summary["download_label"] = new_label
        summary["resources_label"] = new_resources_label
    else:
        previous_links = previous_links if isinstance(previous_links, dict) else {}
        old_download = _clean_link(previous_links.get("download_url") or previous_links.get("url"))
        if not summary.get("download_url") or summary.get("download_url") == old_download:
            summary["download_url"] = new_download
            summary["full_url"] = new_download
        old_resources = _clean_link(previous_links.get("resources_url")) or old_download
        if not summary.get("resources_url") or summary.get("resources_url") == old_resources:
            summary["resources_url"] = new_resources
        old_label = previous_links.get("download_label") or DEFAULT_DOWNLOAD_LABEL
        if not summary.get("download_label") or summary.get("download_label") == old_label:
            summary["download_label"] = new_label
        old_resources_label = previous_links.get("resources_label") or DEFAULT_RESOURCES_LABEL
        if not summary.get("resources_label") or summary.get("resources_label") == old_resources_label:
            summary["resources_label"] = new_resources_label
    summary["download_available"] = bool(summary.get("download_url"))
    summary["requires_full_update"] = bool(
        summary.get("newer_version") and not summary.get("hot_available") and summary.get("download_url")
    )
    return summary


def summarize_update(manifest, current_version=APP_VERSION, links=None):
    manifest = manifest or {}
    link_values = links if isinstance(links, dict) else load_distribution_links()
    latest = str(manifest.get("version") or current_version)
    plugins_url = manifest.get("plugins_zip") or manifest.get("plugins_url")
    web_url = manifest.get("web_zip") or manifest.get("web_url")
    full_url = manifest.get("full_zip") or manifest.get("exe_url") or manifest.get("url")
    manifest_download = (_clean_link(manifest.get("download_url")) or _clean_link(manifest.get("quark_url"))
                         or _clean_link(manifest.get("pan_url")) or _clean_link(full_url))
    file_download = _clean_link(link_values.get("download_url") or link_values.get("url"))
    file_resources = _clean_link(link_values.get("resources_url")) or file_download
    download_url = manifest_download or file_download or DEFAULT_DOWNLOAD_URL
    resources_url = (_clean_link(manifest.get("resources_url"))
                     or _clean_link(manifest.get("resources_pan_url"))
                     or file_resources or DEFAULT_RESOURCES_URL)
    hot_available = bool(plugins_url or web_url)
    newer = compare_versions(latest, current_version) > 0
    return {
        "current_version": current_version,
        "latest_version": latest,
        "newer_version": newer,
        "update_available": bool(newer or hot_available),
        "hot_available": hot_available,
        "plugins_available": bool(plugins_url),
        "web_available": bool(web_url),
        "requires_full_update": bool(newer and not hot_available and download_url),
        "download_available": bool(download_url),
        "full_url": download_url,
        "download_url": download_url,
        "download_label": str(manifest.get("download_label") or link_values.get("download_label") or DEFAULT_DOWNLOAD_LABEL),
        "target_dir": str(manifest.get("target_dir") or DEFAULT_TARGET_DIR),
        "delete_files": _string_list(manifest.get("delete_files")) or list(DEFAULT_DELETE_FILES),
        "keep_files": _string_list(manifest.get("keep_files")) or list(DEFAULT_KEEP_FILES),
        "resources_url": str(resources_url),
        "resources_label": str(manifest.get("resources_label") or link_values.get("resources_label") or DEFAULT_RESOURCES_LABEL),
        "resources_notes": str(manifest.get("resources_notes") or DEFAULT_RESOURCES_NOTES),
        "release_date": str(manifest.get("release_date") or ""),
        "notes": str(manifest.get("notes") or ""),
    }


def check_for_update(manifest_url, current_version=APP_VERSION, fetcher=None, links=None):
    return summarize_update(fetch_manifest(manifest_url, fetcher=fetcher), current_version, links=links)


def _utc_iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _read_update_state(state_path):
    try:
        data = json.loads(Path(state_path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_update_state(state_path, state):
    _atomic_write_bytes(state_path, json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8"))


def daily_update_check(manifest_url, state_path, current_version=APP_VERSION, fetcher=None, now=None, force=False,
                       links=None):
    """Fetch manifest at most once per 24h, caching summary in ``state_path``.

    ``force=True`` bypasses the 24h throttle (used by manual refresh).  On network
    failure returns the previous cached summary marked ``stale=True`` when available.
    ``download_links.json`` is re-read on every call so editing the link file takes
    effect even while the manifest summary itself is still cached.
    """
    if not isinstance(manifest_url, str) or not manifest_url.lower().startswith(("http://", "https://")):
        raise ValueError("更新清单地址必须是 http/https URL")
    now_ts = float(now) if now is not None else time.time()
    current_links = links if isinstance(links, dict) else load_distribution_links()
    with _DAILY_LOCK:
        state = _read_update_state(state_path)
        has_previous_links = "distribution_links" in state
        previous_links = state.get("distribution_links") if isinstance(state.get("distribution_links"), dict) else {}
        same_url = state.get("manifest_url") == manifest_url
        cached_summary = state.get("summary") if same_url and isinstance(state.get("summary"), dict) else None
        if cached_summary is not None and cached_summary.get("current_version") != current_version:
            cached_summary = None
        checked_ts = float(state.get("checked_ts") or 0) if same_url else 0.0
        if (not force and cached_summary is not None and now_ts >= checked_ts
                and now_ts - checked_ts < UPDATE_CHECK_INTERVAL):
            result = dict(cached_summary)
            if not has_previous_links or current_links != previous_links:
                _overlay_distribution_links(result, previous_links if has_previous_links else None, current_links)
                state.update({
                    "distribution_links": current_links,
                    "summary": dict(result),
                })
                _write_update_state(state_path, state)
            result.update({
                "from_cache": True,
                "checked_at": state.get("checked_at") or _utc_iso(checked_ts),
                "manifest_url": manifest_url,
            })
            return result
        try:
            manifest = fetch_manifest(manifest_url, fetcher=fetcher)
            summary = summarize_update(manifest, current_version, links=current_links)
        except Exception as exc:
            if cached_summary is not None:
                result = dict(cached_summary)
                if not has_previous_links or current_links != previous_links:
                    _overlay_distribution_links(result, previous_links if has_previous_links else None, current_links)
                result.update({
                    "from_cache": True,
                    "stale": True,
                    "error": str(exc),
                    "checked_at": state.get("checked_at") or _utc_iso(checked_ts),
                    "manifest_url": manifest_url,
                })
                return result
            if isinstance(exc, ValueError):
                raise
            raise ValueError("检查更新失败：%s" % exc) from exc
        checked_at = _utc_iso(now_ts)
        summary.update({
            "from_cache": False,
            "stale": False,
            "checked_at": checked_at,
            "manifest_url": manifest_url,
        })
        _write_update_state(state_path, {
            "manifest_url": manifest_url,
            "checked_ts": now_ts,
            "checked_at": checked_at,
            "distribution_links": current_links,
            "summary": summary,
        })
        return dict(summary)


def _download_zip_bytes(url, expected_sha256=None, fetcher=None):
    if not isinstance(url, str) or not url.lower().startswith(("http://", "https://")):
        raise ValueError("热更新包地址必须是 http/https URL")
    fetcher = fetcher or _request_bytes
    try:
        data = fetcher(url)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("下载热更新包失败：%s" % exc) from exc
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError("热更新包内容无效")
    data = bytes(data)
    if len(data) > MAX_DOWNLOAD_BYTES:
        raise ValueError("热更新包过大")
    if expected_sha256:
        digest = hashlib.sha256(data).hexdigest()
        if digest.lower() != str(expected_sha256).strip().lower():
            raise ValueError("热更新包校验失败（sha256 不匹配）")
    return data


def _zip_safe_name(name):
    if not name or "\\" in name:
        return None
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or any(part in ("", ".") for part in path.parts):
        return None
    return path


def _atomic_write_bytes(target, data):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".hot-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, str(target))
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def apply_plugins_zip(zip_bytes, sites_dir, backup_dir=None):
    """Apply flat *_crawler.py files from a zip into sites_dir (with backup)."""
    sites_dir = Path(sites_dir)
    sites_dir.mkdir(parents=True, exist_ok=True)
    updated = []
    total = 0
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            safe = _zip_safe_name(info.filename)
            if safe is None or len(safe.parts) != 1:
                continue
            name = safe.name
            if not CRAWLER_NAME_RE.fullmatch(name):
                continue
            total += info.file_size
            if total > MAX_EXTRACT_BYTES:
                raise ValueError("热更新包解压后过大")
            data = archive.read(info)
            target = sites_dir / name
            if target.exists() and backup_dir is not None:
                Path(backup_dir).mkdir(parents=True, exist_ok=True)
                _atomic_write_bytes(Path(backup_dir) / name, target.read_bytes())
            _atomic_write_bytes(target, data)
            updated.append(name)
    if not updated:
        raise ValueError("插件热更新包中没有有效的 *_crawler.py 文件")
    return updated


def apply_web_zip(zip_bytes, web_dir):
    """Apply index.html + assets/* from a zip into web_dir (atomic per file)."""
    web_dir = Path(web_dir)
    web_dir.mkdir(parents=True, exist_ok=True)
    updated = []
    total = 0
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            safe = _zip_safe_name(info.filename)
            if safe is None:
                continue
            parts = safe.parts
            if parts == ("index.html",):
                rel = Path("index.html")
            elif len(parts) >= 2 and parts[0] == "assets":
                rel = Path(*parts)
            else:
                continue
            total += info.file_size
            if total > MAX_EXTRACT_BYTES:
                raise ValueError("热更新包解压后过大")
            data = archive.read(info)
            _atomic_write_bytes(web_dir / rel, data)
            updated.append(str(safe))
    if "index.html" not in updated:
        raise ValueError("界面热更新包缺少 index.html")
    return updated


def apply_hot_update(manifest_url, sites_dir, web_dir, backup_root=None, current_version=APP_VERSION, fetcher=None):
    manifest = fetch_manifest(manifest_url, fetcher=fetcher)
    summary = summarize_update(manifest, current_version)
    plugins_url = manifest.get("plugins_zip") or manifest.get("plugins_url")
    web_url = manifest.get("web_zip") or manifest.get("web_url")
    if not plugins_url and not web_url:
        raise ValueError("该更新清单没有可热更新的站点插件或界面包，请下载完整 EXE 更新")
    backup_root = Path(backup_root) if backup_root is not None else None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    result = {"latest_version": summary["latest_version"], "current_version": current_version,
              "notes": summary["notes"], "plugins": [], "web_files": [], "requires_full_update": summary["requires_full_update"],
              "full_url": summary["full_url"]}
    if plugins_url:
        data = _download_zip_bytes(plugins_url, manifest.get("plugins_sha256"), fetcher=fetcher)
        backup_dir = (backup_root / ("plugins-" + stamp)) if backup_root else None
        result["plugins"] = apply_plugins_zip(data, sites_dir, backup_dir=backup_dir)
    if web_url:
        data = _download_zip_bytes(web_url, manifest.get("web_sha256"), fetcher=fetcher)
        result["web_files"] = apply_web_zip(data, web_dir)
    return result
