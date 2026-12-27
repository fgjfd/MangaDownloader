from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class RenderOptions:
    """Per-download rendering and transport settings."""

    image_referer: str = None
    image_hosts: tuple = ()
    decrypt: dict = None
    decrypt_map: dict = None
    image_ext: str = 'jpg'
    name_padding: int = 0
    chapter_folder_naming: str = 'number'
    first_timeout: int = 8
    retry_timeout: int = 15
    download_thread_count: int = 4
    use_thread_only: bool = False
    create_zip: bool = False

    def to_dict(self):
        """Return a JSON-compatible shallow representation."""
        return asdict(self)
