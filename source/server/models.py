"""Frozen, JSON-compatible domain models shared by backend and UI layers."""
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from typing import Any, Dict, List, Optional, Type, TypeVar, Union, get_args, get_origin, get_type_hints

T = TypeVar("T", bound="Model")


def _plain(value: Any) -> Any:
    if is_dataclass(value):
        return {item.name: _plain(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _restore(annotation: Any, value: Any) -> Any:
    origin = get_origin(annotation)
    args = get_args(annotation)
    if value is None:
        return None
    if origin in (list, List):
        item_type = args[0] if args else Any
        return [_restore(item_type, item) for item in value]
    if origin in (dict, Dict):
        item_type = args[1] if len(args) > 1 else Any
        return {key: _restore(item_type, item) for key, item in value.items()}
    if origin is Union:
        for option in args:
            if option is type(None):
                continue
            try:
                return _restore(option, value)
            except (TypeError, ValueError):
                continue
        return value
    if isinstance(annotation, type) and issubclass(annotation, Model) and isinstance(value, dict):
        return annotation.from_dict(value)
    return value


class Model:
    """Mixin providing recursive dictionary conversion for frozen dataclasses."""

    def to_dict(self) -> Dict[str, Any]:
        return _plain(self)

    @classmethod
    def from_dict(cls: Type[T], data: Dict[str, Any]) -> T:
        annotations = get_type_hints(cls)
        allowed = {item.name for item in fields(cls)}
        values = {key: _restore(annotations.get(key, Any), value) for key, value in data.items() if key in allowed}
        return cls(**values)


@dataclass(frozen=True)
class ImageRef(Model):
    url: str = ""
    referer: Optional[str] = None
    kind: str = "http"
    decrypt: Optional[Dict[str, Any]] = None
    headers: Optional[Dict[str, str]] = None
    source_urls: Dict[str, Any] = field(default_factory=dict)
    fetched_at: Optional[str] = None


@dataclass(frozen=True)
class SiteInfo(Model):
    site_id: str = ""
    name: str = ""
    url: str = ""
    file_path: str = ""
    requires_login: bool = False
    supports_cookie: bool = False
    login_note: str = ""
    needs_browser: bool = True
    home_mode: str = "search_only"
    capabilities: List[str] = field(default_factory=list)
    load_error: Optional[str] = None
    source_urls: Dict[str, Any] = field(default_factory=dict)
    fetched_at: Optional[str] = None


@dataclass(frozen=True)
class HomeItem(Model):
    title: str = ""
    comic_ref: str = ""
    detail_url: str = ""
    cover: Optional[ImageRef] = None
    cover_url: str = ""
    tags: List[str] = field(default_factory=list)
    subtitle: str = ""
    latest_chapter: str = ""
    chapter_ref: str = ""
    chapter_url: str = ""
    source_urls: Dict[str, Any] = field(default_factory=dict)
    fetched_at: Optional[str] = None


@dataclass(frozen=True)
class HomeSection(Model):
    id: str = ""
    title: str = ""
    layout: str = "grid"
    section_url: str = ""
    items: List[HomeItem] = field(default_factory=list)
    source_urls: Dict[str, Any] = field(default_factory=dict)
    fetched_at: Optional[str] = None


@dataclass(frozen=True)
class HomeFeed(Model):
    site_id: str = ""
    home_url: str = ""
    fetched_at: Optional[str] = None
    status: str = "ok"
    notice: str = ""
    sections: List[HomeSection] = field(default_factory=list)
    source_urls: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ComicSummary(Model):
    site_id: str = ""
    comic_ref: str = ""
    title: str = ""
    cover: Optional[ImageRef] = None
    cover_url: str = ""
    detail_url: str = ""
    tags: List[str] = field(default_factory=list)
    subtitle: str = ""
    latest_chapter: str = ""
    source_urls: Dict[str, Any] = field(default_factory=dict)
    fetched_at: Optional[str] = None


@dataclass(frozen=True)
class ChapterRef(Model):
    chapter_ref: str = ""
    index: int = 0
    title: str = ""
    url: str = ""
    locked: bool = False
    image_count: int = 0
    source_urls: Dict[str, Any] = field(default_factory=dict)
    fetched_at: Optional[str] = None


@dataclass(frozen=True)
class ComicDetail(Model):
    site_id: str = ""
    comic_ref: str = ""
    title: str = ""
    cover: Optional[ImageRef] = None
    cover_url: str = ""
    detail_url: str = ""
    author: str = ""
    description: str = ""
    status: str = ""
    tags: List[str] = field(default_factory=list)
    chapters: List[ChapterRef] = field(default_factory=list)
    preview_supported: bool = True
    preview_reason: str = ""
    source_urls: Dict[str, Any] = field(default_factory=dict)
    fetched_at: Optional[str] = None


@dataclass(frozen=True)
class ChapterImages(Model):
    site_id: str = ""
    chapter_ref: str = ""
    title: str = ""
    index: int = 0
    images: List[ImageRef] = field(default_factory=list)
    total: int = 0
    preview_supported: bool = True
    reason: str = ""
    source_urls: Dict[str, Any] = field(default_factory=dict)
    fetched_at: Optional[str] = None


@dataclass(frozen=True)
class PageResult(Model):
    site_id: str = ""
    items: List[ComicSummary] = field(default_factory=list)
    page: int = 1
    has_more: bool = False
    total: Optional[int] = None
    source_url: str = ""
    fetched_at: Optional[str] = None
    source_urls: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class MediaDescriptor(Model):
    media_id: str = ""
    site_id: str = ""
    image_ref: Optional[ImageRef] = None
    created_at: Optional[str] = None
    source_urls: Dict[str, Any] = field(default_factory=dict)
    fetched_at: Optional[str] = None


@dataclass(frozen=True)
class DownloadRequest(Model):
    site_id: str = ""
    comic_ref: str = ""
    chapter_refs: List[str] = field(default_factory=list)
    options: Dict[str, Any] = field(default_factory=dict)
    dry_run: bool = False
    source_urls: Dict[str, Any] = field(default_factory=dict)
    fetched_at: Optional[str] = None


@dataclass(frozen=True)
class JobState(Model):
    id: str = ""
    site_id: str = ""
    site_name: str = ""
    comic_title: str = ""
    comic_ref: str = ""
    cover_media_id: Optional[str] = None
    chapter_refs: List[str] = field(default_factory=list)
    chapters: List[Dict[str, Any]] = field(default_factory=list)
    options: Dict[str, Any] = field(default_factory=dict)
    status: str = "queued"
    progress: Dict[str, Any] = field(default_factory=dict)
    logs: List[str] = field(default_factory=list)
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    created_at: Optional[str] = None
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    dry_run: bool = False
    source_urls: Dict[str, Any] = field(default_factory=dict)
    fetched_at: Optional[str] = None


@dataclass(frozen=True)
class HealthCheck(Model):
    name: str = ""
    ok: bool = False
    skipped: bool = False
    reason: str = ""
    duration_ms: int = 0
    details: Optional[Dict[str, Any]] = None
    source_urls: Dict[str, Any] = field(default_factory=dict)
    fetched_at: Optional[str] = None


@dataclass(frozen=True)
class SiteHealth(Model):
    site_id: str = ""
    status: str = "unverified"
    checks: List[HealthCheck] = field(default_factory=list)
    home_mode: str = "search_only"
    fallback: str = ""
    checked_at: Optional[str] = None
    duration_ms: int = 0
    version: str = "1"
    notice: str = ""
    source_urls: Dict[str, Any] = field(default_factory=dict)
    fetched_at: Optional[str] = None


@dataclass(frozen=True)
class AppError(Model):
    code: str = ""
    message: str = ""
    details: Optional[Dict[str, Any]] = None
    source_urls: Dict[str, Any] = field(default_factory=dict)
    fetched_at: Optional[str] = None
