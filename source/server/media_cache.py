"""Persistent media descriptors and bounded on-disk image cache."""
import json
import os
import re
import tempfile
import time
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Union

from server.models import ImageRef, MediaDescriptor
from server.paths import media_dir

MEDIA_ID_RE = re.compile(r"^[a-f0-9]{24}$")
EXTENSIONS = ("jpg", "png", "gif", "webp", "avif", "heif", "bmp")
CONTENT_TYPES = {
    "jpg": "image/jpeg", "png": "image/png", "gif": "image/gif",
    "webp": "image/webp", "avif": "image/avif", "heif": "image/heif",
    "bmp": "image/bmp",
}


def content_type_for_ext(ext: str) -> str:
    """Return a safe content type for a detected extension."""
    return CONTENT_TYPES.get(ext.lower().lstrip("."), "application/octet-stream")


def _atomic_json(path: Path, value: Dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=str(path.parent), delete=False)
    try:
        with handle:
            json.dump(value, handle, ensure_ascii=False, sort_keys=True)
            handle.flush()
        os.replace(handle.name, str(path))
    finally:
        if os.path.exists(handle.name):
            os.unlink(handle.name)


def _read_json(path: Path) -> Optional[Dict[str, object]]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _clean_image_ref(image_ref: ImageRef) -> ImageRef:
    headers = image_ref.headers
    safe_headers = None
    if headers is not None:
        safe_headers = {key: value for key, value in headers.items() if key.lower() != "cookie"}
    return ImageRef(
        url=image_ref.url,
        referer=image_ref.referer,
        kind=image_ref.kind,
        decrypt=image_ref.decrypt,
        headers=safe_headers,
        source_urls=image_ref.source_urls,
        fetched_at=image_ref.fetched_at,
    )


class MediaRegistry:
    """Map stable media IDs to cookie-free, persisted image descriptors."""

    def __init__(self, cache_root: Optional[Union[str, Path]] = None, index_dir: Optional[Union[str, Path]] = None) -> None:
        self.cache_root = Path(cache_root) if cache_root is not None else media_dir()
        self.index_dir = Path(index_dir) if index_dir is not None else self.cache_root / "index"
        self._memory: Dict[str, MediaDescriptor] = {}
        self._persisted: Set[str] = set()

    def register(self, site_id: str, image_ref: Union[ImageRef, Dict[str, object]]) -> str:
        """Persist an image reference and return its deterministic identifier."""
        ref = image_ref if isinstance(image_ref, ImageRef) else ImageRef.from_dict(image_ref)
        ref = _clean_image_ref(ref)
        decrypt_fingerprint = json.dumps(ref.decrypt or {}, sort_keys=True, separators=(",", ":"))
        identity = "\x1f".join((site_id, ref.url, ref.referer or "", decrypt_fingerprint))
        media_id = sha256(identity.encode("utf-8")).hexdigest()[:24]
        existing = self._memory.get(media_id)
        if existing is None:
            existing = MediaDescriptor(
                media_id=media_id,
                site_id=site_id,
                image_ref=ref,
                created_at=datetime.utcnow().isoformat() + "Z",
            )
            self._memory[media_id] = existing
        if media_id not in self._persisted:
            index_path = self.index_dir / (media_id + ".json")
            if not index_path.exists():
                _atomic_json(index_path, existing.to_dict())
            self._persisted.add(media_id)
        return media_id

    def get(self, media_id: str) -> Optional[MediaDescriptor]:
        """Return a descriptor from memory or its valid disk index entry."""
        if MEDIA_ID_RE.fullmatch(media_id) is None:
            return None
        if media_id in self._memory:
            return self._memory[media_id]
        raw = _read_json(self.index_dir / (media_id + ".json"))
        if raw is None:
            return None
        try:
            descriptor = MediaDescriptor.from_dict(raw)
            if descriptor.media_id != media_id or descriptor.image_ref is None:
                return None
        except (TypeError, ValueError, KeyError):
            return None
        self._memory[media_id] = descriptor
        return descriptor

    def list_media(self, media_ids: Iterable[str]) -> List[MediaDescriptor]:
        """Return valid descriptors in the requested order."""
        return [descriptor for media_id in media_ids if (descriptor := self.get(media_id)) is not None]

    def purge_site(self, site_id: str) -> List[str]:
        """Remove index descriptors for a site and return their media IDs."""
        removed: List[str] = []
        if self.index_dir.exists():
            for path in list(self.index_dir.glob("*.json")):
                if path.name.endswith(".meta.json"):
                    continue
                raw = _read_json(path)
                if raw is None:
                    continue
                if raw.get("site_id") == site_id or raw.get("siteId") == site_id:
                    media_id = path.stem
                    self._memory.pop(media_id, None)
                    try:
                        path.unlink()
                    except OSError:
                        pass
                    removed.append(media_id)
        for media_id in list(self._memory):
            descriptor = self._memory.get(media_id)
            if descriptor is not None and descriptor.site_id == site_id:
                self._memory.pop(media_id, None)
                if media_id not in removed:
                    removed.append(media_id)
        return removed


class MediaCacheStore:
    """Store image bytes by site and media ID, with size-bounded LRU eviction."""

    def __init__(self, cache_root: Optional[Union[str, Path]] = None, max_bytes: Optional[int] = None, settings_provider=None) -> None:
        self.cache_root = Path(cache_root) if cache_root is not None else media_dir()
        self.max_bytes = max_bytes
        self.settings_provider = settings_provider
        self._in_use: Set[str] = set()
        self._touch_written: Dict[str, float] = {}
        self._touch_interval = 300.0

    def _path(self, media_id: str, site_id: str, ext: str) -> Path:
        return self.cache_root / site_id / (media_id + "." + ext.lstrip("."))

    def _meta_path(self, media_id: str) -> Path:
        return self.cache_root / "index" / (media_id + ".meta.json")

    def get(self, media_id: str, site_id: str, ext: str) -> Optional[bytes]:
        """Read a cache entry, treating missing or corrupt files as misses."""
        path = self._path(media_id, site_id, ext)
        try:
            data = path.read_bytes()
        except OSError:
            return None
        self.touch(media_id)
        return data

    def put(self, media_id: str, site_id: str, ext: str, data: bytes) -> Path:
        """Atomically write bytes and update LRU metadata."""
        path = self._path(media_id, site_id, ext)
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile("wb", dir=str(path.parent), delete=False)
        try:
            with handle:
                handle.write(data)
            os.replace(handle.name, str(path))
        finally:
            if os.path.exists(handle.name):
                os.unlink(handle.name)
        self.touch(media_id, len(data))
        return path

    def touch(self, media_id: str, size: Optional[int] = None) -> None:
        """Update last-used metadata for a cache entry (hit touches are throttled)."""
        now = time.time()
        meta_path = self._meta_path(media_id)
        if size is None:
            previous = self._touch_written.get(media_id)
            if previous is not None and now - previous < self._touch_interval and meta_path.exists():
                return
        current = _read_json(meta_path) or {}
        actual_size = size if size is not None else int(current.get("size", 0))
        _atomic_json(meta_path, {"media_id": media_id, "size": actual_size, "last_used": now})
        self._touch_written[media_id] = now

    def total_bytes(self) -> int:
        """Return the byte size of all cached media files."""
        total = 0
        if not self.cache_root.exists():
            return 0
        for path in self.cache_root.glob("*/*"):
            if path.is_file() and path.suffix.lstrip(".") in EXTENSIONS:
                try:
                    total += path.stat().st_size
                except OSError:
                    continue
        return total

    def enforce_limit(self) -> None:
        """Evict least-recently-used entries until the configured limit holds."""
        limit = self.max_bytes
        if self.settings_provider is not None:
            settings = self.settings_provider() or {}
            value = settings.get("media_cache_max_mb") if isinstance(settings, dict) else None
            if value is not None:
                limit = int(value) * 1024 * 1024
        if limit is None:
            return
        entries = []
        total = 0
        for path in self.cache_root.glob("*/*"):
            if not path.is_file() or path.suffix.lstrip(".") not in EXTENSIONS:
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            total += size
            media_id = path.stem
            if media_id in self._in_use:
                continue
            metadata = _read_json(self._meta_path(media_id)) or {}
            entries.append((float(metadata.get("last_used", path.stat().st_mtime)), size, path))
        for _, size, path in sorted(entries, key=lambda item: item[0]):
            if total <= limit:
                break
            try:
                path.unlink()
                total -= size
            except OSError:
                continue

    def clear(self) -> None:
        """Remove cached media and LRU metadata without touching descriptors."""
        self._touch_written.clear()
        if not self.cache_root.exists():
            return
        for path in self.cache_root.glob("*/*"):
            if path.is_file() and (path.suffix.lstrip(".") in EXTENSIONS or path.name.endswith(".meta.json")):
                try:
                    path.unlink()
                except OSError:
                    continue

    def purge_site(self, site_id: str, media_ids: Optional[Iterable[str]] = None) -> None:
        """Delete cached image files and LRU metadata belonging to one site."""
        import shutil
        site_dir = self.cache_root / site_id
        if site_dir.is_dir():
            shutil.rmtree(str(site_dir), ignore_errors=True)
        for media_id in media_ids or []:
            if MEDIA_ID_RE.fullmatch(str(media_id)) is None:
                continue
            meta = self._meta_path(str(media_id))
            try:
                meta.unlink()
            except OSError:
                pass
