# -*- coding: utf-8 -*-
"""后台文件夹遍历监控器：检测视频文件状态、文件锁定/写入状态及已压缩判定。"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Optional

from PySide6.QtCore import QThread, Signal

from config import OUTPUT_DIR_NAME, VIDEO_EXTS, WatchConfig, is_under_dir, resolve_output_dir
from utils import check_file_writing_status, directory_available, probe_duration


class FileStatus:
    WAITING = "等待处理"
    PROCESSING = "🎬 压缩中"
    COMPLETED = "✅ 已完成"
    SKIPPED_ALREADY = "⏩ 已跳过 (YS 已有同名 MP4)"
    SKIPPED_WRITING = "⏳ 暂跳过 (正在录制/写入)"
    FAILED = "❌ 压缩失败"
    RETRY_LATER = "⏳ 源文件未同步完整，稍后重试"
    OFFLINE = "⏸ 来源掉线，恢复后重试"
    RETRY_READ = "⏳ 暂时无法读取，等待重试"


@dataclass
class ScannedFile:
    file_path: Path
    rel_path: str
    size_mb: float
    duration: float
    status: str
    progress: int = 0


class FolderWatcherWorker(QThread):
    scan_completed_signal = Signal(list)
    log_signal = Signal(str)
    status_signal = Signal(str)

    def __init__(self, watch_cfg: WatchConfig) -> None:
        super().__init__()
        self.watch_cfg = watch_cfg
        self._stopped = Event()
        self.known_status_map: dict[str, tuple[str, int]] = {}  # filepath_str -> (status, progress)
        self.forced_paths: set[str] = set()
        self.excluded_paths = {self._path_key(Path(p)) for p in watch_cfg.excluded_paths}

    @staticmethod
    def _path_key(path: Path) -> str:
        """用于 Windows 下不区分大小写的稳定路径比较。"""
        try:
            return str(path.resolve()).casefold()
        except OSError:
            return str(path.absolute()).casefold()

    def stop(self) -> None:
        self._stopped.set()

    def is_stopped(self) -> bool:
        return self._stopped.is_set()

    def update_file_status(self, file_path: Path, status: str, progress: int = 0) -> None:
        self.known_status_map[str(file_path)] = (status, progress)

    def force_process(self, file_path: Path) -> None:
        """让指定文件绕过已有产物与写入冷却检查。"""
        path_str = str(file_path)
        self.forced_paths.add(path_str)
        self.known_status_map.pop(path_str, None)

    def set_force_compress(self, enabled: bool) -> None:
        """实时更新强制压缩设置，并清除由已有产物产生的跳过缓存。"""
        self.watch_cfg.force_compress = enabled
        if enabled:
            self.known_status_map = {
                path: value
                for path, value in self.known_status_map.items()
                if value[0] != FileStatus.SKIPPED_ALREADY
            }

    def exclude_path(self, file_path: Path) -> None:
        """将文件加入本次及后续持久化配置使用的排除集合。"""
        path_str = str(file_path)
        self.excluded_paths.add(self._path_key(file_path))
        self.forced_paths.discard(path_str)
        self.known_status_map.pop(path_str, None)

    @staticmethod
    def _is_in_output_dir(path: Path, root_path: Path) -> bool:
        """压缩输出目录不参与扫描，避免将产物再次作为源视频处理。"""
        try:
            parent_parts = path.relative_to(root_path).parts[:-1]
        except ValueError:
            parent_parts = path.parts[:-1]
        return any(part.casefold() == OUTPUT_DIR_NAME.casefold() for part in parent_parts)

    @staticmethod
    def _has_compressed_output(source: Path, output_dir: Optional[Path] = None) -> bool:
        """检查输出目录（默认源文件同级的 YS）中是否已有同名 MP4，匹配时忽略输出前缀。"""
        output_dir = output_dir or source.parent / OUTPUT_DIR_NAME
        source_stem = source.stem.casefold()
        try:
            # 如果目录中同时有 video.mkv 和 myvideo.mkv，myvideo.mp4 应只归属于
            # 后者，避免把另一个源文件名误当作 video 的输出前缀。
            sibling_source_stems = {
                item.stem.casefold()
                for item in source.parent.iterdir()
                if item.is_file() and item.suffix.casefold() in VIDEO_EXTS
            }
            for candidate in output_dir.iterdir():
                if candidate.name.startswith(".imm-") and ".part." in candidate.name:
                    continue
                if not candidate.is_file() or candidate.suffix.casefold() != ".mp4":
                    continue

                candidate_stem = candidate.stem.casefold()
                # 先按完整文件名匹配，避免把源文件名本身的 _数字误删；随后再兼容
                # unique_path 为重名产物追加的 _数字。
                stem_variants = [candidate_stem]
                base, separator, counter = candidate_stem.rpartition("_")
                if separator and counter.isdigit():
                    stem_variants.append(base)

                for comparable_stem in stem_variants:
                    if comparable_stem == source_stem:
                        return True
                    if not comparable_stem.endswith(source_stem):
                        continue
                    if (comparable_stem in sibling_source_stems
                            and comparable_stem != source_stem):
                        continue
                    # YS 是专用输出目录，源文件名前的任意文本都视为输出前缀。
                    return True
        except OSError:
            pass
        return False

    def scan_once(self) -> list[ScannedFile]:
        cfg = self.watch_cfg
        root_path = Path(cfg.watch_dir)
        if not cfg.watch_dir or not directory_available(root_path):
            return []

        try:
            if cfg.recursive:
                candidates = [p for p in root_path.rglob("*") if p.is_file()]
            else:
                candidates = [p for p in root_path.iterdir() if p.is_file()]
        except OSError:
            raise  # 交给 run() 保留列表，避免误发空快照
        except Exception as exc:
            self.log_signal.emit(f"扫描文件夹失败: {exc}")
            return []

        results: list[ScannedFile] = []

        for p in candidates:
            if self.is_stopped():
                break

            # YS 是压缩产物专用目录。递归扫描时必须先整体排除，
            # 以免输出文件被再次识别为新的待压缩视频。
            if self._is_in_output_dir(p, root_path) or is_under_dir(p, cfg.output_root):
                continue

            if self._path_key(p) in self.excluded_paths:
                continue

            if p.suffix.lower() not in VIDEO_EXTS:
                continue

            # 计算相对路径
            try:
                rel_str = str(p.relative_to(root_path))
            except ValueError:
                rel_str = p.name

            path_str = str(p)

            # 已经有记忆的状态（如正在压缩/已完成/失败）
            try:
                size_mb = p.stat().st_size / (1024 * 1024)
            except OSError:
                if not directory_available(root_path):
                    return []
                continue  # 扫描中单个文件被移动或删除
            known = self.known_status_map.get(path_str)
            if known is not None:
                st, pct = known
                results.append(ScannedFile(
                    file_path=p,
                    rel_path=rel_str,
                    size_mb=size_mb,
                    duration=0.0,  # 已经有状态时不重测探针
                    status=st,
                    progress=pct,
                ))
                continue

            # 1. 仅检查输出目录（默认源视频同级 YS）中的同名 MP4；输出前缀不参与判定。
            # 单文件右键强制和全局强制压缩均可绕过该检查。
            if (not cfg.force_compress and path_str not in self.forced_paths
                    and self._has_compressed_output(
                        p, resolve_output_dir(p, cfg.output_root, root_path))):
                st, pct = FileStatus.SKIPPED_ALREADY, 100
                self.known_status_map[path_str] = (st, pct)
                results.append(ScannedFile(p, rel_str, size_mb, 0.0, st, pct))
                continue

            # 2. 检查文件是否正在被录制/写入独占中（多重防护），支持用户手动强制跳过检测
            if path_str not in self.forced_paths:
                is_locked, remaining_sec, reason = check_file_writing_status(p, cfg.min_stable_sec)
                if is_locked:
                    if remaining_sec > 0:
                        st_desc = f"⏳ 暂跳过 (还需 {remaining_sec}s 冷却)"
                    else:
                        st_desc = f"⏳ 暂跳过 ({reason})"
                    results.append(ScannedFile(p, rel_str, size_mb, 0.0, st_desc, 0))
                    continue

            # 3. 正常可压缩文件
            dur = probe_duration(p)
            st, pct = FileStatus.WAITING, 0
            self.known_status_map[path_str] = (st, pct)
            results.append(ScannedFile(p, rel_str, size_mb, dur, st, pct))

        return results

    def run(self) -> None:
        self.status_signal.emit("后台监控已启动")
        root = Path(self.watch_cfg.watch_dir)
        while not self.is_stopped():
            # 掉线保留上一次列表。即使在枚举或探测途中断开，也不能让监控线程退出。
            try:
                scanned = self.scan_once() if directory_available(root) else None
            except OSError as exc:
                self.log_signal.emit(f"扫描中断，稍后重试：{exc}")
                scanned = None
            if self.is_stopped():
                break
            online = scanned is not None and directory_available(root)
            if online:
                self.scan_completed_signal.emit(scanned)

            # 定时循环等待
            if not self.watch_cfg.enable_timer:
                break

            interval = max(3, self.watch_cfg.interval_sec) if online else 2
            self._stopped.wait(interval)

        self.status_signal.emit("后台监控已停止")
