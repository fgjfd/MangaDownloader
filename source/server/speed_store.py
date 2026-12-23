"""Persistent average site load-speed samples used by the site wall."""
import datetime
import json
import math
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

_SITE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
MAX_SAMPLES = 20
MIN_SPEED_MS = 1.0
MAX_SPEED_MS = 600000.0


class SiteSpeedStore:
    """Rolling per-site average load time with atomic JSON persistence."""

    def __init__(self, path: Optional[Path] = None, clock=None, max_samples: int = MAX_SAMPLES) -> None:
        self.path = Path(path) if path is not None else None
        self.clock = clock or time.time
        self.max_samples = max(1, int(max_samples))
        self._lock = threading.RLock()
        self._sites: Dict[str, Dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if self.path is None or not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return
        sites = raw.get("sites") if isinstance(raw, dict) else None
        if not isinstance(sites, dict):
            return
        for site_id, entry in sites.items():
            if not isinstance(site_id, str) or _SITE_ID_RE.fullmatch(site_id) is None:
                continue
            if not isinstance(entry, dict):
                continue
            samples: List[float] = []
            for value in entry.get("samples", []):
                if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                    if MIN_SPEED_MS <= float(value) <= MAX_SPEED_MS:
                        samples.append(round(float(value), 1))
            if samples:
                self._sites[site_id] = {"samples": samples[-self.max_samples:],
                                        "updated_at": entry.get("updated_at")}

    def _save_locked(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(prefix=".site-speed-", suffix=".tmp", dir=str(self.path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump({"version": 1, "sites": self._sites}, handle, ensure_ascii=False, indent=2)
                    handle.flush()
                os.replace(temp_name, str(self.path))
            finally:
                if os.path.exists(temp_name):
                    os.unlink(temp_name)
        except OSError:
            pass

    def record(self, site_id: str, duration_ms: float) -> Dict[str, Any]:
        site_id = str(site_id or "")
        if _SITE_ID_RE.fullmatch(site_id) is None:
            raise ValueError("invalid site id")
        try:
            value = float(duration_ms)
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid duration_ms") from exc
        if not math.isfinite(value) or value < MIN_SPEED_MS or value > MAX_SPEED_MS:
            raise ValueError("duration_ms out of range")
        now = self.clock()
        stamp = datetime.datetime.utcfromtimestamp(float(now)).isoformat() + "Z"
        with self._lock:
            entry = self._sites.setdefault(site_id, {"samples": [], "updated_at": None})
            samples = list(entry.get("samples") or [])
            samples.append(round(value, 1))
            entry["samples"] = samples[-self.max_samples:]
            entry["updated_at"] = stamp
            self._save_locked()
            return self._summary_locked(site_id, entry)

    @staticmethod
    def _summary_locked(site_id: str, entry: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        samples = list((entry or {}).get("samples") or [])
        if not samples:
            return {"site_id": site_id, "speed_ms": None, "speed_samples": 0, "speed_updated_at": None}
        return {
            "site_id": site_id,
            "speed_ms": round(sum(samples) / len(samples), 1),
            "speed_samples": len(samples),
            "speed_updated_at": (entry or {}).get("updated_at"),
        }

    def summary(self, site_id: str) -> Dict[str, Any]:
        with self._lock:
            return self._summary_locked(site_id, self._sites.get(site_id))

    def all_summaries(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            return {site_id: self._summary_locked(site_id, entry) for site_id, entry in self._sites.items()}
