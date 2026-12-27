"""FIFO download job state, bounded concurrency, persistence, and progress events."""
import copy
import datetime
import json
import os
import tempfile
import threading
import time
import traceback
import uuid
from collections import deque
from pathlib import Path

from server.events import EventHub
from server.models import DownloadRequest, JobState

TERMINAL_STATUSES = ("completed", "failed", "cancelled")
ACTIVE_STATUSES = ("queued", "collecting", "downloading", "finalizing")


class JobCancelled(Exception):
    """Raised by a runner when a user's cancellation was observed."""


def _now_iso(clock):
    value = clock()
    if isinstance(value, datetime.datetime):
        return value.isoformat()
    return datetime.datetime.fromtimestamp(float(value)).isoformat()


def _clamp_concurrency(value, default=1):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(1, min(8, parsed))


class JobManager:
    """Manage download jobs with configurable concurrency and optional JSON persistence."""

    def __init__(self, event_hub=None, runner=None, max_concurrent_jobs=1,
                 settings_provider=None, clock=None, persist_path=None):
        self.event_hub = event_hub or EventHub()
        self.runner = runner
        self.settings_provider = settings_provider
        self.clock = clock or time.time
        self.max_concurrent_jobs = _clamp_concurrency(max_concurrent_jobs, 1)
        self.persist_path = Path(persist_path) if persist_path else None
        self.log_dir = (self.persist_path.parent / "logs" / "jobs") if self.persist_path is not None else None
        self._jobs = {}
        self._cancel = {}
        self._pending = deque()
        self._running = set()
        self._lock = threading.RLock()
        self._dispatch = threading.Condition(threading.RLock())
        self._persist_lock = threading.RLock()
        self._progress_clock = {}
        self._progress_bytes = {}
        self._last_progress_emit = {}
        self._eta_started = {}
        self._last_persist = 0.0
        self._stopping = False
        self._workers = []
        self._load_persisted()
        with self._dispatch:
            self._ensure_workers_locked()
            self._dispatch.notify_all()

    # ------------------------------------------------------------------ dispatch
    def _desired_concurrency(self):
        value = self.max_concurrent_jobs
        if self.settings_provider is not None:
            try:
                settings = self.settings_provider() or {}
                if isinstance(settings, dict) and "max_concurrent_jobs" in settings:
                    value = settings.get("max_concurrent_jobs")
            except (TypeError, ValueError):
                pass
        return _clamp_concurrency(value, self.max_concurrent_jobs)

    def _ensure_workers_locked(self):
        if self._stopping:
            return
        desired = self._desired_concurrency()
        while len(self._workers) < desired:
            index = len(self._workers) + 1
            worker = threading.Thread(target=self._worker, name="download-jobs-%d" % index, daemon=True)
            self._workers.append(worker)
            worker.start()

    def refresh_concurrency(self):
        """Apply a changed settings value immediately without restarting jobs."""
        with self._dispatch:
            self._ensure_workers_locked()
            self._dispatch.notify_all()

    def _emit(self, event_type, data):
        self.event_hub.publish({"type": event_type, "data": copy.deepcopy(data), "ts": self.clock()})

    # ------------------------------------------------------------------ persistence
    def _load_persisted(self):
        if self.persist_path is None or not self.persist_path.is_file():
            return
        try:
            raw = json.loads(self.persist_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return
        rows = raw.get("jobs") if isinstance(raw, dict) else raw
        if not isinstance(rows, list):
            return
        resumed = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                job = JobState.from_dict(row)
            except (TypeError, ValueError, KeyError):
                continue
            if not job.id or job.id in self._jobs:
                continue
            if job.status in ACTIVE_STATUSES:
                values = job.to_dict()
                progress = dict(values.get("progress") or {})
                progress.update({"phase": "queued", "speed_bps": 0.0, "eta_seconds": None,
                                 "images_done": 0, "images_total": 0, "chapters_done": 0,
                                 "bytes_done": 0, "percent": 0.0})
                values.update(status="queued", error=None, started_at=None, finished_at=None, progress=progress)
                job = JobState.from_dict(values)
                resumed.append(job.id)
            self._jobs[job.id] = job
            self._cancel[job.id] = threading.Event()
        self._pending.extend(resumed)
        if resumed:
            self._persist()

    def _persist(self):
        if self.persist_path is None:
            return
        with self._persist_lock:
            try:
                self.persist_path.parent.mkdir(parents=True, exist_ok=True)
                payload = {"version": 1, "jobs": [job.to_dict() for job in self.list()]}
                fd, temp_name = tempfile.mkstemp(prefix=".jobs-", suffix=".tmp", dir=str(self.persist_path.parent))
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        json.dump(payload, handle, ensure_ascii=False, indent=2)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(temp_name, str(self.persist_path))
                finally:
                    if os.path.exists(temp_name):
                        os.unlink(temp_name)
                self._last_persist = float(self.clock())
            except (OSError, TypeError, ValueError):
                pass

    # ------------------------------------------------------------------ public API
    @staticmethod
    def _request(request):
        return request if isinstance(request, DownloadRequest) else DownloadRequest.from_dict(request)

    def submit(self, request):
        """Validate and enqueue a download request immediately."""
        parsed = self._request(request)
        if not parsed.chapter_refs:
            raise ValueError("chapter_refs must not be empty")
        options = dict(parsed.options)
        dry_run = bool(parsed.dry_run or options.get("dry_run", False))
        job_id = uuid.uuid4().hex[:12]
        chapters = list(options.get("chapters", []))
        progress = {"phase": "queued", "chapters_total": len(chapters), "chapters_done": 0,
                    "images_total": 0, "images_done": 0, "bytes_done": 0,
                    "speed_bps": 0.0, "percent": 0.0, "eta_seconds": None}
        job = JobState(id=job_id, site_id=parsed.site_id,
                       site_name=str(options.get("site_name", parsed.site_id)),
                       comic_title=str(options.get("comic_title", parsed.comic_ref)),
                       comic_ref=parsed.comic_ref, cover_media_id=options.get("cover_media_id"),
                       chapter_refs=list(parsed.chapter_refs), chapters=chapters, options=options,
                       progress=progress, created_at=_now_iso(self.clock), dry_run=dry_run)
        with self._lock:
            self._jobs[job_id] = job
            self._cancel[job_id] = threading.Event()
        with self._dispatch:
            self._pending.append(job_id)
            self._ensure_workers_locked()
            self._dispatch.notify_all()
        self._persist()
        self._emit("job.updated", job.to_dict())
        return job

    def get(self, job_id):
        """Return a defensive immutable job snapshot."""
        with self._lock:
            job = self._jobs.get(job_id)
            return copy.deepcopy(job) if job is not None else None

    def list(self):
        """Return jobs in submission order."""
        with self._lock:
            return [copy.deepcopy(job) for job in self._jobs.values()]

    def snapshot(self):
        """Return the JSON-compatible job list."""
        return [job.to_dict() for job in self.list()]

    def _replace(self, job_id, **changes):
        with self._lock:
            old = self._jobs[job_id]
            values = old.to_dict()
            values.update(changes)
            new = JobState.from_dict(values)
            self._jobs[job_id] = new
        return new

    def set_phase(self, job_id, phase):
        """Set phase and publish an immediate update."""
        now = float(self.clock())
        with self._lock:
            current = self._jobs.get(job_id)
            if current is None:
                return None
            progress = dict(current.progress)
            previous_phase = progress.get("phase")
            progress["phase"] = phase
            if phase == "downloading" and previous_phase != "downloading":
                self._eta_started[job_id] = now
            elif phase == "queued":
                self._eta_started.pop(job_id, None)
            values = current.to_dict()
            values.update(progress=progress, status=phase if phase != "queued" else "queued")
            job = JobState.from_dict(values)
            self._jobs[job_id] = job
        self._persist()
        self._emit("job.updated", job.to_dict())
        return job

    def update_chapters(self, job_id, chapters):
        """Replace chapter metadata and initialize chapter progress."""
        with self._lock:
            current = self._jobs.get(job_id)
            if current is None:
                return None
            progress = dict(current.progress)
            progress["chapters_total"] = len(chapters)
            values = current.to_dict()
            values.update(chapters=copy.deepcopy(chapters), progress=progress)
            job = JobState.from_dict(values)
            self._jobs[job_id] = job
        self._persist()
        self._emit("job.updated", job.to_dict())
        return job

    def update_progress(self, job_id, downloaded_bytes=0, **updates):
        """Atomically update progress, calculate percent, speed, and ETA."""
        now = float(self.clock())
        emit_job = None
        persist_now = False
        with self._lock:
            current = self._jobs.get(job_id)
            if current is None:
                return None
            if current.status in TERMINAL_STATUSES:
                return current
            progress = dict(current.progress)
            progress.update(updates)
            progress["bytes_done"] = progress.get("bytes_done", 0) + downloaded_bytes
            previous_time = self._progress_clock.get(job_id, now)
            elapsed = now - previous_time
            if elapsed > 0:
                progress["speed_bps"] = (progress["bytes_done"] - self._progress_bytes.get(job_id, 0)) / elapsed
            self._progress_clock[job_id] = now
            self._progress_bytes[job_id] = progress["bytes_done"]
            total = progress.get("images_total", 0) or 0
            done = progress.get("images_done", 0) or 0
            chapters_total = progress.get("chapters_total", 0) or 0
            chapters_done = progress.get("chapters_done", 0) or 0
            page_total = progress.get("chapter_pages_total", 0) or 0
            page_done = progress.get("chapter_pages_done", 0) or 0
            if total:
                progress["percent"] = 10.0 + 80.0 * min(1.0, float(done) / total)
            elif progress.get("chapters_total"):
                chapters_total_int = max(1, int(progress["chapters_total"]))
                # 浏览器渲染站点总页数未知：用当前章节的翻页进度让百分比在章内也持续前进
                fraction = 0.0
                if page_total > 0 and page_done > 0 and chapters_done < chapters_total_int:
                    fraction = min(1.0, float(page_done) / float(page_total))
                progress["percent"] = 10.0 + 80.0 * min(
                    1.0, (float(chapters_done) + fraction) / chapters_total_int)
            started = self._eta_started.setdefault(job_id, now)
            elapsed_total = now - started
            if total > 0 and done >= total:
                progress["eta_seconds"] = 0.0
            elif total > done > 0 and elapsed_total > 0:
                # Use the overall image count and cumulative elapsed time per
                # completed image instead of noisy per-callback byte speed.
                seconds_per_image = elapsed_total / float(done)
                progress["eta_seconds"] = round((total - done) * seconds_per_image, 1)
            elif not total and chapters_total and elapsed_total > 0:
                if chapters_done == 0 and page_total > page_done > 0:
                    # 首章没有章节耗时数据时，按当前章节页速估算整单剩余时间
                    seconds_per_page = elapsed_total / float(page_done)
                    remaining_pages = ((page_total - page_done)
                                       + max(0, chapters_total - 1) * page_total)
                    progress["eta_seconds"] = round(remaining_pages * seconds_per_page, 1)
                elif 0 < chapters_done < chapters_total:
                    # 浏览器渲染站点（如图片加密）总页数运行时才知道，按章节估时
                    seconds_per_chapter = elapsed_total / float(chapters_done)
                    progress["eta_seconds"] = round((chapters_total - chapters_done) * seconds_per_chapter, 1)
                else:
                    progress["eta_seconds"] = None
            else:
                progress["eta_seconds"] = None
            values = current.to_dict()
            values["progress"] = progress
            job = JobState.from_dict(values)
            self._jobs[job_id] = job
            last = self._last_progress_emit.get(job_id, 0.0)
            if now - last >= 0.25:
                self._last_progress_emit[job_id] = now
                emit_job = job
            if now - self._last_persist >= 2.0:
                persist_now = True
        if emit_job is not None:
            self._emit("job.updated", emit_job.to_dict())
        if persist_now:
            self._persist()
        return job

    def append_log(self, job_id, line):
        """Append a bounded log line to job state and its log file, then emit a log event."""
        job = self.get(job_id)
        if job is None:
            return None
        logs = list(job.logs[-499:]) + [str(line)]
        job = self._replace(job_id, logs=logs)
        self._append_log_file(job_id, str(line))
        self._emit("job.log", {"job_id": job_id, "line": str(line)})
        return job

    def job_log_path(self, job_id):
        if self.log_dir is None:
            return None
        if not job_id or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for ch in str(job_id)):
            return None
        return self.log_dir / (str(job_id) + ".log")

    def job_state_path(self, job_id):
        if self.persist_path is None:
            return None
        if not job_id or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for ch in str(job_id)):
            return None
        return self.persist_path.parent / "jobs_state" / (str(job_id) + ".json")

    def load_job_state(self, job_id):
        path = self.job_state_path(job_id)
        if path is None or not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None

    def save_job_state(self, job_id, state):
        path = self.job_state_path(job_id)
        if path is None:
            return None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=str(path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(state, handle, ensure_ascii=False, indent=2)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp_name, str(path))
            finally:
                if os.path.exists(temp_name):
                    os.unlink(temp_name)
            return path
        except (OSError, TypeError, ValueError):
            return None

    def delete_job_state(self, job_id):
        path = self.job_state_path(job_id)
        if path is not None and path.is_file():
            try:
                path.unlink()
            except OSError:
                pass

    def _append_log_file(self, job_id, line):
        path = self.job_log_path(job_id)
        if path is None:
            return None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write("[%s] %s\n" % (_now_iso(self.clock), line))
        except OSError:
            pass
        return path

    def ensure_log_file(self, job_id):
        """Create/fill the per-job log file from persisted logs and return its path."""
        path = self.job_log_path(job_id)
        if path is None:
            return None
        job = self.get(job_id)
        if job is None:
            return None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.is_file() or path.stat().st_size == 0:
                existing = list(job.logs)
                with path.open("w", encoding="utf-8") as handle:
                    if not existing:
                        handle.write("[%s] 任务 %s（%s / %s）日志\n" % (
                            job.created_at or _now_iso(self.clock), job.id,
                            job.site_name or job.site_id, job.comic_title or job.comic_ref))
                    for line in existing:
                        handle.write("[%s] %s\n" % (job.created_at or _now_iso(self.clock), line))
        except OSError:
            pass
        return path

    def finish(self, job_id, status, result=None, error=None):
        """Set a terminal state and emit completion immediately (first terminal state wins)."""
        with self._lock:
            current = self._jobs.get(job_id)
            if current is None:
                return None
            if current.status in TERMINAL_STATUSES:
                return current
            if status in ("completed", "cancelled"):
                # Remove resume state before exposing the terminal status so readers
                # never observe a completed job with a stale section-state file.
                self.delete_job_state(job_id)
            progress = dict(current.progress)
            progress["phase"] = status
            progress["percent"] = 100.0 if status == "completed" else progress.get("percent", 0.0)
            progress["eta_seconds"] = 0.0
            values = current.to_dict()
            values.update(status=status, result=result, error=error, progress=progress,
                          finished_at=_now_iso(self.clock))
            job = JobState.from_dict(values)
            self._jobs[job_id] = job
            self._last_progress_emit[job_id] = float(self.clock())
            self._eta_started.pop(job_id, None)
        self._persist()
        self._emit("job.completed", job.to_dict())
        return job

    def cancel(self, job_id):
        """Cancel a job immediately; the state becomes cancelled without waiting for the worker."""
        with self._lock:
            job = self._jobs.get(job_id)
            event = self._cancel.get(job_id)
        if job is None:
            raise KeyError(job_id)
        event.set()
        if job.status in TERMINAL_STATUSES:
            return self.get(job_id)
        # Mark cancelled immediately so UI/REST never stays stuck in downloading/queued.
        return self.finish(job_id, "cancelled", error="cancelled")

    def _clear_runtime_progress(self, job_id):
        self._progress_clock.pop(job_id, None)
        self._progress_bytes.pop(job_id, None)
        self._eta_started.pop(job_id, None)

    def _queued_progress(self, job):
        return {
            "phase": "queued",
            "chapters_total": len(job.chapters or []),
            "chapters_done": 0,
            "images_total": 0,
            "images_done": 0,
            "bytes_done": 0,
            "speed_bps": 0.0,
            "percent": 0.0,
            "eta_seconds": None,
        }

    def _enqueue_existing(self, job_id, updated):
        with self._dispatch:
            if job_id not in self._pending:
                self._pending.append(job_id)
            self._ensure_workers_locked()
            self._dispatch.notify_all()
        self._persist()
        self._emit("job.updated", self.get(job_id).to_dict())
        return self.get(job_id)

    def retry_failed(self, job_id):
        """Retry failed images for failed or partially completed jobs."""
        job = self.get(job_id)
        if job is None:
            raise KeyError(job_id)
        result = job.result if isinstance(job.result, dict) else {}
        if job.status not in ("failed", "completed") or not result.get("failed_json_path"):
            raise ValueError("only jobs with failed images can be retried")
        if str(result.get("render_mode") or "").strip():
            # 浏览器渲染站点的失败条目是整章级伪条目（url 为空），不能按单图 HTTP 重试，
            # 改为只把失败章节重新走一遍完整的浏览器渲染下载流程
            return self._retry_browser_chapters(job, result)
        with self._lock:
            self._cancel[job_id] = threading.Event()
            self._clear_runtime_progress(job_id)
            values = job.to_dict()
            values.update(status="queued", error=None, finished_at=None, started_at=None)
            options = dict(job.options)
            options["_retry"] = True
            values["options"] = options
            values["progress"] = self._queued_progress(job)
            self._jobs[job_id] = JobState.from_dict(values)
        return self._enqueue_existing(job_id, self._jobs[job_id])

    def _retry_browser_chapters(self, job, result):
        """浏览器渲染任务重试：仅重新下载失败章节，并清空旧结果走完整下载流程。"""
        failed = result.get("failed_downloads")
        failed_indexes = set()
        if isinstance(failed, list):
            for item in failed:
                if not isinstance(item, dict):
                    continue
                try:
                    failed_indexes.add(int(item.get("chapter_num")))
                except (TypeError, ValueError):
                    continue
        chapters = [dict(item) for item in (job.chapters or []) if isinstance(item, dict)]
        selected = []
        if failed_indexes:
            for item in chapters:
                try:
                    if int(item.get("index") or 0) in failed_indexes:
                        selected.append(item)
                except (TypeError, ValueError):
                    continue
        refs = [str(item.get("chapter_ref")) for item in selected if item.get("chapter_ref")]
        if not refs:
            # 无法定位失败章节时退回原始章节列表，保证任务仍可继续
            refs = list(job.chapter_refs)
            selected = chapters
        with self._lock:
            self._cancel[job.id] = threading.Event()
            self._clear_runtime_progress(job.id)
            values = job.to_dict()
            options = dict(job.options)
            options.pop("_retry", None)
            values.update(status="queued", error=None, started_at=None, finished_at=None,
                          result=None, chapter_refs=refs,
                          chapters=selected or list(job.chapters or []), options=options)
            values["progress"] = {
                "phase": "queued", "chapters_total": len(refs), "chapters_done": 0,
                "images_total": 0, "images_done": 0, "bytes_done": 0,
                "speed_bps": 0.0, "percent": 0.0, "eta_seconds": None,
            }
            self._jobs[job.id] = JobState.from_dict(values)
        return self._enqueue_existing(job.id, self._jobs[job.id])

    def redownload(self, job_id):
        """Re-run a failed job from scratch using its original chapter selection."""
        job = self.get(job_id)
        if job is None:
            raise KeyError(job_id)
        if job.status != "failed":
            raise ValueError("only failed jobs can be redownloaded")
        with self._lock:
            self._cancel[job_id] = threading.Event()
            self._clear_runtime_progress(job_id)
            values = job.to_dict()
            options = dict(job.options)
            options.pop("_retry", None)
            values.update(
                status="queued",
                error=None,
                result=None,
                started_at=None,
                finished_at=None,
                options=options,
                progress=self._queued_progress(job),
            )
            self._jobs[job_id] = JobState.from_dict(values)
        return self._enqueue_existing(job_id, self._jobs[job_id])

    def delete(self, job_id):
        """Delete a finished job/history record (active jobs must be cancelled first)."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(job_id)
            if job.status not in TERMINAL_STATUSES:
                raise ValueError("only finished jobs can be deleted")
            self._jobs.pop(job_id, None)
            self._cancel.pop(job_id, None)
            self._progress_clock.pop(job_id, None)
            self._progress_bytes.pop(job_id, None)
            self._last_progress_emit.pop(job_id, None)
            self._eta_started.pop(job_id, None)
        log_path = self.job_log_path(job_id)
        if log_path is not None:
            try:
                if log_path.is_file():
                    log_path.unlink()
            except OSError:
                pass
        self.delete_job_state(job_id)
        self._persist()
        self._emit("job.deleted", {"id": job_id})
        return True

    def clear_history(self):
        """Delete all terminal job records without touching active downloads."""
        with self._lock:
            ids = [job.id for job in self._jobs.values() if job.status in TERMINAL_STATUSES]
        deleted = []
        for job_id in ids:
            try:
                self.delete(job_id)
                deleted.append(job_id)
            except (KeyError, ValueError):
                continue
        return deleted

    # ------------------------------------------------------------------ workers
    def _process_job(self, job_id):
        job = self.get(job_id)
        if job is None or job.status != "queued":
            return
        self._replace(job_id, status="collecting", started_at=_now_iso(self.clock))
        self._append_log_file(job_id, "开始处理任务：%s / %s" % (job.site_name or job.site_id, job.comic_title or job.comic_ref))
        self._persist()
        self._emit("job.updated", self.get(job_id).to_dict())
        try:
            if job.dry_run:
                for phase in ("collecting", "downloading", "finalizing"):
                    if self._cancel[job_id].is_set() or self.get(job_id).status in TERMINAL_STATUSES:
                        raise JobCancelled()
                    self.set_phase(job_id, phase)
                    self.append_log(job_id, "dry-run: " + phase)
                self.finish(job_id, "completed", result={
                    "output_dir": "", "failed_downloads": [], "failed_json_path": None,
                    "zip_path": None, "render_mode": None, "dry_run": True})
                return
            runner = self.runner
            if runner is None:
                from server.download_runner import DownloadRunner
                runner = DownloadRunner(manager=self)
            callback = runner.run_job if hasattr(runner, "run_job") else runner
            callback(self.get(job_id), self, self._cancel[job_id])
            current = self.get(job_id)
            if current is not None and current.status not in TERMINAL_STATUSES:
                self.finish(job_id, "completed", result=current.result)
        except JobCancelled:
            self._append_log_file(job_id, "任务已取消")
            self.finish(job_id, "cancelled", error="cancelled")
        except Exception as exc:
            if self._stopping:
                # App shutdown closes the interpreter/executors while daemon job
                # threads are still unwinding. Keep the persisted job active so
                # it resumes on next startup instead of being marked failed.
                return
            current = self.get(job_id)
            if current is not None and current.status not in TERMINAL_STATUSES:
                detail = "%s: %s" % (type(exc).__name__, exc)
                self.append_log(job_id, "任务失败：%s" % detail)
                try:
                    for line in traceback.format_exc().rstrip().splitlines()[-25:]:
                        self._append_log_file(job_id, "  " + line)
                except Exception:
                    pass
                self.finish(job_id, "failed", error=detail, result=current.result)

    def _worker(self):
        while True:
            with self._dispatch:
                job_id = None
                while True:
                    if self._stopping:
                        return
                    desired = self._desired_concurrency()
                    if self._pending and len(self._running) < desired:
                        candidate = self._pending.popleft()
                        with self._lock:
                            exists = candidate in self._jobs and self._jobs[candidate].status == "queued"
                        if exists:
                            job_id = candidate
                            self._running.add(job_id)
                            break
                        continue
                    self._dispatch.wait(0.5)
            try:
                self._process_job(job_id)
            finally:
                with self._dispatch:
                    self._running.discard(job_id)
                    self._dispatch.notify_all()

    def shutdown(self, timeout=5):
        """Stop dispatcher workers; unfinished jobs remain persisted as queued/active for next startup."""
        with self._dispatch:
            self._stopping = True
            workers = list(self._workers)
            self._dispatch.notify_all()
        deadline = time.time() + max(0.1, timeout)
        for worker in workers:
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            worker.join(timeout=remaining)
