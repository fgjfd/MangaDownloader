"""Atomic file-write helpers shared by the downloader and plugins."""
import os
import re
import tempfile
from pathlib import Path


def safe_path_component(value, fallback="comic"):
    """Sanitize one untrusted title/name used as a filesystem directory component."""
    name = re.sub(r'[\\/:*?"<>|\r\n\t]', " ", str(value or ""))
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name or name in (".", ".."):
        return fallback
    return name


def atomic_write_bytes(path, data):
    """Write bytes to a sibling temp file then atomically replace the target."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix="." + target.name + ".", suffix=".part", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(temp_name, str(target))
    finally:
        if os.path.exists(temp_name):
            try:
                os.unlink(temp_name)
            except OSError:
                pass
    return target


def atomic_write_text(path, text, encoding="utf-8"):
    return atomic_write_bytes(path, str(text).encode(encoding))
