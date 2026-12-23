"""Atomic JSON snapshots for browse/catalog results."""
import json
import logging
import re
import time
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional, Union

from server.models import HomeFeed, Model
from server.paths import catalog_dir
from server.refs import REF_RE

LOGGER = logging.getLogger(__name__)
SITE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
HOME_CACHE_TTL_SECONDS = 24 * 60 * 60


class CatalogStore:
    """Persist catalog snapshots beneath a single catalog root."""

    def __init__(self, root: Optional[Union[str, Path]] = None) -> None:
        self.root = Path(root).resolve() if root is not None else catalog_dir()
        self.comics = self.root / "comics"
        self.chapters = self.root / "chapters"
        self.homes = self.root / "homes"
        self.categories = self.root / "categories"

    def _path(self, kind: str, ref: Optional[str] = None) -> Path:
        if ref is not None and REF_RE.fullmatch(ref) is None:
            raise ValueError("invalid reference")
        return self.root / ("home.json" if kind == "home" else "%s/%s.json" % (kind, ref))

    @staticmethod
    def _plain(value: Any) -> Any:
        return value.to_dict() if isinstance(value, Model) else value

    def _write(self, path: Path, value: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".catalog-", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._plain(value), handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(name, str(path))
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def _read(self, path: Path) -> Optional[Dict[str, Any]]:
        try:
            with path.open("r", encoding="utf-8") as handle:
                value = json.load(handle)
            return value if isinstance(value, dict) else None
        except FileNotFoundError:
            return None
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            LOGGER.warning("catalog read failed for %s: %s", path, exc)
            return None

    def _home_path(self, site_id: str) -> Path:
        site_id = str(site_id or "")
        if SITE_ID_RE.fullmatch(site_id) is None:
            raise ValueError("invalid site id")
        return self.homes / (site_id + ".json")

    def save_home(self, value: Union[HomeFeed, Dict[str, Any]]) -> None:
        payload = self._plain(value)
        site_id = payload.get("site_id") if isinstance(payload, dict) else ""
        if site_id and SITE_ID_RE.fullmatch(str(site_id)):
            self._write(self._home_path(str(site_id)), payload)
        # Keep legacy single snapshot for old callers/tests.
        self._write(self._path("home"), payload)

    def load_home(self, site_id: Optional[str] = None) -> Optional[HomeFeed]:
        path = self._home_path(site_id) if site_id else self._path("home")
        value = self._read(path)
        return HomeFeed.from_dict(value) if value is not None else None

    def home_cache_age(self, site_id: str) -> Optional[float]:
        try:
            path = self._home_path(site_id)
            if not path.is_file():
                return None
            return max(0.0, time.time() - path.stat().st_mtime)
        except (OSError, ValueError):
            return None

    def load_home_cached(self, site_id: str, ttl_seconds: int = HOME_CACHE_TTL_SECONDS) -> Optional[HomeFeed]:
        age = self.home_cache_age(site_id)
        if age is None or age > ttl_seconds:
            return None
        try:
            value = self.load_home(site_id)
        except ValueError:
            return None
        if value is None or (value.site_id and value.site_id != site_id):
            return None
        return value

    def save_comic(self, comic_ref: str, value: Any) -> None:
        self._write(self._path("comics", comic_ref), value)

    def load_comic(self, comic_ref: str) -> Optional[Dict[str, Any]]:
        return self._read(self._path("comics", comic_ref))

    def save_chapter(self, chapter_ref: str, value: Any) -> None:
        self._write(self._path("chapters", chapter_ref), value)

    def load_chapter(self, chapter_ref: str) -> Optional[Dict[str, Any]]:
        return self._read(self._path("chapters", chapter_ref))

    def _category_path(self, site_id: str, category_id: str, page: int = 1) -> Path:
        if SITE_ID_RE.fullmatch(str(site_id or "")) is None or SITE_ID_RE.fullmatch(str(category_id or "")) is None:
            raise ValueError("invalid category id")
        name = str(category_id) + ("" if int(page or 1) <= 1 else "_p%d" % int(page))
        return self.categories / str(site_id) / (name + ".json")

    def save_category(self, site_id: str, category_id: str, value: Any, page: int = 1) -> None:
        self._write(self._category_path(site_id, category_id, page), value)

    def load_category_cached(self, site_id: str, category_id: str, page: int = 1,
                             ttl_seconds: int = HOME_CACHE_TTL_SECONDS) -> Optional[Dict[str, Any]]:
        try:
            path = self._category_path(site_id, category_id, page)
            if not path.is_file():
                return None
            if time.time() - path.stat().st_mtime > ttl_seconds:
                return None
            return self._read(path)
        except (OSError, ValueError):
            return None

    def load_comic_cached(self, comic_ref: str, ttl_seconds: int = HOME_CACHE_TTL_SECONDS) -> Optional[Dict[str, Any]]:
        try:
            path = self._path("comics", comic_ref)
            if not path.is_file():
                return None
            if time.time() - path.stat().st_mtime > ttl_seconds:
                return None
            return self._read(path)
        except (OSError, ValueError):
            return None

    def clear(self) -> None:
        for path in (self._path("home"),):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        for directory in (self.comics, self.chapters, self.homes, self.categories):
            if directory.exists():
                for path in directory.rglob("*.json"):
                    path.unlink()

    def purge_site(self, site_id: str) -> int:
        """Delete cached home/comic/chapter snapshots that belong to one site."""
        removed = 0
        candidates = [self._path("home")]
        try:
            candidates.append(self._home_path(site_id))
        except ValueError:
            pass
        for directory in (self.comics, self.chapters):
            if directory.exists():
                candidates.extend(directory.glob("*.json"))
        for path in candidates:
            value = self._read(path)
            if value is not None and value.get("site_id") == site_id:
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    pass
        cat_dir = self.categories / str(site_id)
        if cat_dir.is_dir():
            import shutil
            removed += sum(1 for _ in cat_dir.rglob("*.json"))
            shutil.rmtree(str(cat_dir), ignore_errors=True)
        return removed
