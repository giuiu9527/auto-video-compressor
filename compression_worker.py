# -*- coding: utf-8 -*-
"""按实际空闲并发数派发压缩任务，来源掉线时保留队列并等待恢复。"""
from __future__ import annotations

import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Lock
from typing import Optional

from PySide6.QtCore import QThread, Signal

from compressor import SourceNotReadyError, SourceReadError, VideoCompressor
from config import CompressionConfig
from scanner import FileStatus
from utils import directory_available, restart_stable_wait


@dataclass
class _Job:
    source: Path
    root: Path
    cfg: CompressionConfig
    out_dir: Optional[Path]
    read_failures: int = 0
    ready_at: float = 0.0


class VideoCompressorWorker(QThread):
    file_progress_signal = Signal(object, str, int)
    log_signal = Signal(str)
    storage_signal = Signal(bool)
    queue_idle_signal = Signal()

    POLL_SECONDS = 1.0
    RECOVERY_SECONDS = 3.0
    READ_BACKOFF = (5, 15, 30, 60)
    MAX_NOT_READY_RETRIES = 3

    def __init__(self, c_cfg: CompressionConfig, watch_root: Optional[Path] = None) -> None:
        super().__init__()
        self.c_cfg = c_cfg
        self.watch_root = watch_root
        self._lock = Lock()
        self._pending: list[_Job] = []
        self._active: dict[Path, VideoCompressor] = {}
        self._seen: set[Path] = set()
        self._cancelled: set[Path] = set()
        self._not_ready: dict[Path, int] = {}
        self._offline: dict[Path, Optional[float]] = {}  # 首次重新可用的单调时钟时间
        self._stop = Event()
        self._wake = Event()
        self._report_idle = False

    def is_busy(self) -> bool:
        with self._lock:
            return bool(self._pending or self._active)

    def enqueue(self, video_path: Path, cfg: Optional[CompressionConfig] = None,
                out_dir: Optional[Path] = None, *, force: bool = False) -> None:
        with self._lock:
            if video_path in self._seen:
                if not force or video_path in self._active or any(
                        j.source == video_path for j in self._pending):
                    return
            self._seen.add(video_path)
            self._cancelled.discard(video_path)
            root = self.watch_root or Path(video_path.anchor or ".")
            self._pending.append(_Job(video_path, root, cfg or self.c_cfg, out_dir))
            self._report_idle = True
        self._wake.set()

    def force_enqueue(self, video_path: Path, out_dir: Optional[Path] = None) -> None:
        self.enqueue(video_path, out_dir=out_dir, force=True)

    def cancel_queued(self, video_path: Path) -> bool:
        """已开始的编码不强制终止，但排除后不能因掉线被重新加入队列。"""
        with self._lock:
            if video_path in self._active:
                self._cancelled.add(video_path)
            for i, job in enumerate(self._pending):
                if job.source == video_path:
                    self._pending.pop(i)
                    self._seen.discard(video_path)
                    self._wake.set()
                    return True
        return False

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def _refresh_storage(self, running: dict[Future, _Job]) -> None:
        # 自动监控检查完整根目录，手动拖入按盘符/网络共享分别暂停。
        with self._lock:
            roots = {j.root for j in self._pending}
        roots.update(j.root for j in running.values())
        if self.watch_root:
            roots.add(self.watch_root)
        was_offline = bool(self._offline)
        for root in self._offline.keys() - roots:
            del self._offline[root]
        for root in roots:
            if not directory_available(root):
                if root not in self._offline:
                    self.log_signal.emit(f"⏸ 来源目录不可用：{root}，暂停压缩并保留队列，等待自动恢复。")
                    for future, job in running.items():
                        if job.root == root and not future.done():
                            self._active[job.source].interrupt()
                self._offline[root] = None
            elif root in self._offline:
                since = self._offline[root]
                if since is None:
                    self._offline[root] = time.monotonic()
                elif time.monotonic() - since >= self.RECOVERY_SECONDS:
                    del self._offline[root]
                    self.log_signal.emit(f"▶ 来源目录已恢复：{root}，自动重试中断的视频并继续压缩。")
        if bool(self._offline) != was_offline:
            self.storage_signal.emit(bool(self._offline))

    def _take_next(self) -> Optional[_Job]:
        now = time.monotonic()
        with self._lock:
            for i, job in enumerate(self._pending):
                if job.root not in self._offline and now >= job.ready_at:
                    self._active[job.source] = VideoCompressor(
                        job.cfg, self.log_signal.emit, self._stop.is_set)
                    return self._pending.pop(i)
        return None

    def _compress_one(self, job: _Job) -> Path:
        def progress(pct: int) -> None:
            self.file_progress_signal.emit(job.source, FileStatus.PROCESSING, pct)

        progress(0)
        return self._active[job.source].compress(job.source, out_dir=job.out_dir, progress_cb=progress)

    @staticmethod
    def _read_error(exc: BaseException, source: Path) -> bool:
        if isinstance(exc, SourceReadError):
            return True
        if not isinstance(exc, OSError) or isinstance(exc, PermissionError):
            return False
        # 单文件消失、盘符在一次轮询内闪断。输出路径、磁盘空间和编码错误不应无限重试。
        return bool(exc.filename and Path(exc.filename) == source)

    def _finish(self, job: _Job, exc: Optional[BaseException]) -> None:
        src = job.source
        interrupted = self._active[src].interrupted.is_set()
        retry = False
        if exc is None:
            status = FileStatus.COMPLETED
            self._not_ready.pop(src, None)
        elif interrupted or job.root in self._offline:
            retry = True
            status = FileStatus.OFFLINE
            job.ready_at = 0.0
            self.log_signal.emit(f"⏸ [{src.name}] 来源掉线，已保留任务，恢复后从头重试。")
        elif self._read_error(exc, src) and job.read_failures < len(self.READ_BACKOFF):
            delay = self.READ_BACKOFF[job.read_failures]
            job.read_failures += 1
            job.ready_at = time.monotonic() + delay
            retry = True
            status = FileStatus.RETRY_READ
            self.log_signal.emit(f"⚠ [{src.name}] 读取失败，{delay} 秒后重试：{exc}")
        elif isinstance(exc, SourceNotReadyError) and self._not_ready.get(src, 0) < self.MAX_NOT_READY_RETRIES:
            self._not_ready[src] = self._not_ready.get(src, 0) + 1
            restart_stable_wait(src)
            status = FileStatus.RETRY_LATER
            self.log_signal.emit(f"⚠ [{src.name}] {exc}，等待同步稳定后重试 "
                                 f"({self._not_ready[src]}/{self.MAX_NOT_READY_RETRIES})")
        else:
            status = FileStatus.FAILED
            self.log_signal.emit(f"压缩任务失败 [{src.name}]: {exc}")

        with self._lock:
            del self._active[src]
            if src in self._cancelled:
                self._cancelled.discard(src)
                self._seen.discard(src)
                return
            if retry:
                self._pending.insert(0, job)
            elif status == FileStatus.RETRY_LATER:
                self._seen.discard(src)  # 由监控重新进行静止冷却与完整性检测
        self.file_progress_signal.emit(src, status, 100 if exc is None else 0)

    def run(self) -> None:
        workers = max(1, self.c_cfg.max_workers)
        running: dict[Future, _Job] = {}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            try:
                while not self._stop.is_set():
                    self._wake.clear()
                    self._refresh_storage(running)
                    for future in list(running):
                        if future.done():
                            self._finish(running.pop(future), future.exception())
                    # 只派发空闲槽位。正在等待的任务始终留在可暂停、可取消的队列里。
                    while len(running) < workers and not self._stop.is_set():
                        job = self._take_next()
                        if job is None:
                            break
                        future = pool.submit(self._compress_one, job)
                        running[future] = job
                        future.add_done_callback(lambda _: self._wake.set())
                    with self._lock:
                        idle = self._report_idle and not self._pending and not running
                        if idle:
                            self._report_idle = False
                    if idle:
                        self.queue_idle_signal.emit()
                    self._wake.wait(self.POLL_SECONDS)
            finally:
                for compressor in self._active.values():
                    compressor.interrupt()
