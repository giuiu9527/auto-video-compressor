# -*- coding: utf-8 -*-
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import sys
import time
import unittest
from unittest.mock import patch

from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import QApplication

from compression_worker import VideoCompressorWorker
from compressor import SourceReadError, VideoCompressor
from config import CompressionConfig, WatchConfig, resolve_output_dir
from main_window import ManualDropList, MainWindow
from scanner import FileStatus
from scanner import FolderWatcherWorker
import utils


class CompressedOutputDetectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.output_dir = self.root / "YS"
        self.output_dir.mkdir()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def touch(self, relative_path: str) -> Path:
        path = self.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return path

    def test_detects_exact_same_name_mp4_in_ys(self) -> None:
        source = self.touch("示例.mkv")
        self.touch("YS/示例.mp4")
        self.assertTrue(FolderWatcherWorker._has_compressed_output(source))

    def test_detects_prefixed_and_numbered_output(self) -> None:
        source = self.touch("示例.mkv")
        self.touch("YS/(ys)示例_2.mp4")
        self.assertTrue(FolderWatcherWorker._has_compressed_output(source))

    def test_source_name_may_itself_end_with_number(self) -> None:
        source = self.touch("示例_2.mkv")
        self.touch("YS/(ys)示例_2.mp4")
        self.assertTrue(FolderWatcherWorker._has_compressed_output(source))

    def test_ignores_wrong_extension_and_output_outside_ys(self) -> None:
        source = self.touch("示例.mkv")
        self.touch("示例.mp4")
        self.touch("YS/(ys)示例.mkv")
        self.assertFalse(FolderWatcherWorker._has_compressed_output(source))

    def test_does_not_confuse_longer_sibling_name_with_prefix(self) -> None:
        source = self.touch("video.mkv")
        self.touch("myvideo.mkv")
        self.touch("YS/myvideo.mp4")
        self.assertFalse(FolderWatcherWorker._has_compressed_output(source))

    @patch("scanner.probe_duration", return_value=10.0)
    @patch("scanner.check_file_writing_status", return_value=(False, 0, ""))
    def test_force_modes_bypass_existing_output(self, _writing, _duration) -> None:
        source = self.touch("示例.mkv")
        self.touch("YS/示例.mp4")
        worker = FolderWatcherWorker(WatchConfig(watch_dir=str(self.root)))

        self.assertEqual(worker.scan_once()[0].status, FileStatus.SKIPPED_ALREADY)

        worker.set_force_compress(True)
        self.assertEqual(worker.scan_once()[0].status, FileStatus.WAITING)

        single_worker = FolderWatcherWorker(WatchConfig(watch_dir=str(self.root)))
        single_worker.force_process(source)
        self.assertEqual(single_worker.scan_once()[0].status, FileStatus.WAITING)


class OutputRootTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = TemporaryDirectory()
        self.base = Path(self.temp_dir.name)
        self.watch = self.base / "watch"
        self.out = self.base / "A"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def touch(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return path

    def test_default_is_sibling_ys(self) -> None:
        src = self.watch / "01" / "1.mkv"
        self.assertEqual(resolve_output_dir(src, "", self.watch), src.parent / "YS")

    def test_custom_root_keeps_parent_structure(self) -> None:
        src = self.watch / "01" / "sub" / "1.mkv"
        self.assertEqual(resolve_output_dir(src, str(self.out), self.watch), self.out / "01" / "sub")

    def test_custom_root_without_base_keeps_direct_parent(self) -> None:
        src = self.watch / "01" / "1.mkv"
        self.assertEqual(resolve_output_dir(src, str(self.out)), self.out / "01")

    @patch("scanner.probe_duration", return_value=10.0)
    @patch("scanner.check_file_writing_status", return_value=(False, 0, ""))
    def test_scanner_uses_custom_root_and_skips_it(self, _writing, _duration) -> None:
        self.out = self.watch / "A"  # 输出目录位于监控目录内也不能被当作源视频
        self.touch(self.watch / "01" / "1.mkv")
        self.touch(self.watch / "02" / "2.mkv")
        self.touch(self.out / "01" / "(ys)1.mp4")
        worker = FolderWatcherWorker(WatchConfig(watch_dir=str(self.watch), output_root=str(self.out)))
        status = {item.file_path.name: item.status for item in worker.scan_once()}
        self.assertEqual(status, {"1.mkv": FileStatus.SKIPPED_ALREADY, "2.mkv": FileStatus.WAITING})


class StartupAndDropTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_manual_list_accepts_local_file_drop(self) -> None:
        with TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "拖入测试.mkv"
            source.touch()
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(str(source))])
            received: list[Path] = []
            widget = ManualDropList()
            widget.resize(400, 300)
            widget.files_dropped.connect(received.extend)

            enter = QDragEnterEvent(
                QPoint(20, 20), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier
            )
            QApplication.sendEvent(widget.viewport(), enter)
            drop = QDropEvent(
                QPointF(20, 20), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier
            )
            QApplication.sendEvent(widget.viewport(), drop)

            self.assertTrue(enter.isAccepted())
            self.assertTrue(drop.isAccepted())
            self.assertEqual(received, [source])
            widget.close()

    def test_startup_work_is_deferred_until_after_constructor(self) -> None:
        with patch("main_window.QTimer.singleShot") as single_shot, \
                patch.object(MainWindow, "check_updates") as check_updates, \
                patch.object(MainWindow, "_start_one_shot_scan") as start_scan:
            window = MainWindow()

            single_shot.assert_called_once()
            check_updates.assert_not_called()
            start_scan.assert_not_called()
            window.close()

    def test_dropped_video_is_added_to_manual_compression_list(self) -> None:
        with TemporaryDirectory() as temp_dir, \
                patch("main_window.QTimer.singleShot"):
            source = Path(temp_dir) / "手动压缩.mkv"
            source.touch()
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(str(source))])
            window = MainWindow()

            enter = QDragEnterEvent(
                QPoint(20, 20), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier
            )
            QApplication.sendEvent(window.manual_list.viewport(), enter)
            drop = QDropEvent(
                QPointF(20, 20), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier
            )
            QApplication.sendEvent(window.manual_list.viewport(), drop)

            self.assertTrue(drop.isAccepted())
            self.assertEqual(window.manual_list.count(), 1)
            self.assertEqual(Path(window.manual_list.item(0).data(Qt.UserRole)), source)
            self.assertNotIn("未添加视频", window.log_box.toPlainText())
            window.close()

    def test_manual_folder_output_keeps_folder_name(self) -> None:
        with TemporaryDirectory() as temp_dir, \
                patch("main_window.QTimer.singleShot"):
            base = Path(temp_dir)
            folder = base / "01"
            folder.mkdir()
            (folder / "1.mkv").touch()
            single = base / "02" / "2.mkv"
            single.parent.mkdir()
            single.touch()
            window = MainWindow()
            window.edit_manual_output_root.setText(str(base / "A"))
            window._add_manual_paths([folder, single])

            out_dirs = {Path(window.manual_list.item(i).data(Qt.UserRole)).name:
                        window._manual_output_dir(window.manual_list.item(i))
                        for i in range(window.manual_list.count())}
            self.assertEqual(out_dirs, {"1.mkv": base / "A" / "01", "2.mkv": base / "A" / "02"})
            window.close()

    def test_manual_accepts_videos_from_watch_output_folder(self) -> None:
        with TemporaryDirectory() as temp_dir, \
                patch("main_window.QTimer.singleShot"):
            base = Path(temp_dir)
            out_root = base / "压缩视频"
            folder = out_root / "07"
            (folder / "YS").mkdir(parents=True)
            (folder / "1.mp4").touch()
            (folder / "YS" / "1.mp4").touch()  # 拖入文件夹内的 YS 产物仍要排除
            window = MainWindow()
            window.edit_manual_output_root.clear()
            window.edit_output_root.setText(str(out_root))
            window._add_manual_paths([folder])

            names = [Path(window.manual_list.item(i).data(Qt.UserRole)) for i in range(window.manual_list.count())]
            self.assertEqual(names, [folder / "1.mp4"])

            window._clear_manual_list()
            window._add_manual_paths([folder / "YS" / "1.mp4"])  # 直接拖入单个文件总是接受
            self.assertEqual(window.manual_list.count(), 1)

            window._clear_manual_list()
            window._add_manual_paths([base])  # 拖入上层文件夹时，其中的自动监控保存目录被排除
            self.assertEqual(window.manual_list.count(), 0)
            window.close()

    def test_manual_output_defaults_to_sibling_ys_independent_of_watch(self) -> None:
        with TemporaryDirectory() as temp_dir, \
                patch("main_window.QTimer.singleShot"):
            base = Path(temp_dir)
            source = base / "01" / "1.mkv"
            source.parent.mkdir()
            source.touch()
            window = MainWindow()
            window.edit_manual_output_root.clear()
            window.edit_output_root.setText(str(base / "WatchOut"))
            window._add_manual_paths([source])

            self.assertEqual(window._manual_output_dir(window.manual_list.item(0)), source.parent / "YS")
            self.assertEqual(window.collect_watch_config().manual_output_root, "")
            window.close()

    def test_startup_scan_runs_without_blocking_main_thread(self) -> None:
        with TemporaryDirectory() as temp_dir, \
                patch("main_window.QTimer.singleShot"), \
                patch.object(MainWindow, "check_updates"), \
                patch.object(FolderWatcherWorker, "scan_once",
                             side_effect=lambda: (time.sleep(0.3), [])[1]):
            window = MainWindow()
            window.edit_watch_dir.setText(temp_dir)
            started = time.perf_counter()
            window._run_post_show_tasks()
            elapsed = time.perf_counter() - started

            self.assertLess(elapsed, 0.1)
            self.assertIsNotNone(window.scan_once_worker)
            window.scan_once_worker.wait(2000)
            window.close()

    def test_frozen_binary_finds_ffmpeg_inside_internal_directory(self) -> None:
        with TemporaryDirectory() as temp_dir:
            app_dir = Path(temp_dir)
            (app_dir / "bin").mkdir()
            internal_bin = app_dir / "_internal" / "bin"
            internal_bin.mkdir(parents=True)
            (internal_bin / "ffmpeg.exe").touch()
            (internal_bin / "ffprobe.exe").touch()

            with patch.object(sys, "frozen", True, create=True), \
                    patch.object(sys, "executable", str(app_dir / "IMM-Compressor.exe")):
                self.assertEqual(utils._bundled_bin_dir(), internal_bin)

    def test_window_shows_pause_then_recovery_and_keeps_list(self):
        def until(condition):
            deadline = time.monotonic() + 3
            while not condition() and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.01)
            self.assertTrue(condition())

        with TemporaryDirectory() as d, patch("main_window.QTimer.singleShot"), \
                patch.object(VideoCompressorWorker, "POLL_SECONDS", 0.02), \
                patch.object(VideoCompressorWorker, "RECOVERY_SECONDS", 0.05):
            root = Path(d) / "视频"
            root.mkdir()
            (root / "等待.mkv").touch()
            window = MainWindow()
            window.edit_watch_dir.setText(str(root))
            window.chk_auto_start.setChecked(False)
            window.spin_min_stable.setValue(180)
            window.start_watching()
            try:
                until(lambda: window.table.rowCount() == 1)
                offline = root.rename(root.with_name("已断开"))
                until(lambda: "暂停" in window.status_text.text())
                self.assertEqual(window.table.rowCount(), 1)
                offline.rename(root)
                until(lambda: "暂停" not in window.status_text.text())
                self.assertIn("已恢复", window.log_box.toPlainText())
            finally:
                window.stop_watching()
                window.close()


class CloudSyncSafetyTests(unittest.TestCase):
    """云盘同步会保留原始修改时间、元数据可能先于内容到达，必须防止压到不完整的视频。"""

    def setUp(self) -> None:
        self.temp_dir = TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        utils._first_seen_stable.clear()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def make_old_file(self, name: str) -> Path:
        path = self.root / name
        path.write_bytes(b"x" * 1024)
        old = time.time() - 3600
        import os
        os.utime(path, (old, old))
        return path

    @patch("utils.run_cmd")
    def test_old_mtime_alone_does_not_pass_cooldown(self, run_cmd) -> None:
        run_cmd.return_value.returncode = 0
        run_cmd.return_value.stdout = "h264"
        path = self.make_old_file("a.mkv")
        now = time.time()
        with patch("utils.time.time", return_value=now):
            locked, remaining, _ = utils.check_file_writing_status(path, 180)
        self.assertTrue(locked)
        self.assertGreater(remaining, 170)
        with patch("utils.time.time", return_value=now + 181):
            self.assertFalse(utils.check_file_writing_status(path, 180)[0])

    @patch("utils.run_cmd")
    def test_change_in_size_restarts_cooldown(self, run_cmd) -> None:
        run_cmd.return_value.returncode = 0
        run_cmd.return_value.stdout = "h264"
        path = self.make_old_file("b.mkv")
        now = time.time()
        with patch("utils.time.time", return_value=now):
            utils.check_file_writing_status(path, 180)
        with open(path, "ab") as f:
            f.write(b"more")
        import os
        old = time.time() - 3600
        os.utime(path, (old, old))
        with patch("utils.time.time", return_value=now + 181):
            self.assertTrue(utils.check_file_writing_status(path, 180)[0])

    def test_short_output_is_deleted_and_marked_not_ready(self) -> None:
        from compressor import SourceNotReadyError, VideoCompressor
        from config import CompressionConfig
        src = self.make_old_file("src.mkv")
        dst = self.root / "out.mp4"
        dst.write_bytes(b"y")
        comp = VideoCompressor(CompressionConfig(), lambda _msg: None, lambda: False)
        durations = {str(src): 21.3, str(dst): 3.0}
        with patch("compressor.probe_duration", side_effect=lambda p: durations[str(p)]):
            with self.assertRaises(SourceNotReadyError):
                comp._verify_result(src, dst, src.stat(), 21.3, 12.3)
        self.assertFalse(dst.exists())

    def test_source_duration_change_after_encode_is_detected(self) -> None:
        from compressor import SourceNotReadyError, VideoCompressor
        from config import CompressionConfig
        src = self.make_old_file("src.mkv")
        dst = self.root / "out.mp4"
        dst.write_bytes(b"y")
        comp = VideoCompressor(CompressionConfig(), lambda _msg: None, lambda: False)
        with patch("compressor.probe_duration", side_effect=lambda p: 6633.3 if p == src else 12.3):
            with self.assertRaises(SourceNotReadyError):
                comp._verify_result(src, dst, src.stat(), 21.3, 12.3)
        self.assertFalse(dst.exists())

    def test_complete_output_passes(self) -> None:
        from compressor import VideoCompressor
        from config import CompressionConfig
        src = self.make_old_file("src.mkv")
        dst = self.root / "out.mp4"
        dst.write_bytes(b"y")
        comp = VideoCompressor(CompressionConfig(), lambda _msg: None, lambda: False)
        with patch("compressor.probe_duration", side_effect=lambda p: 6633.3 if p == src else 6624.2):
            comp._verify_result(src, dst, src.stat(), 6633.3, 6624.3)
        self.assertTrue(dst.exists())


class OutageTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "挂载目录"
        self.root.mkdir()
        self.out = Path(tmp.name) / "压缩视频"
        self.worker = VideoCompressorWorker(CompressionConfig(), self.root)
        self.worker.POLL_SECONDS = 0.02
        self.worker.RECOVERY_SECONDS = 0.08
        self.worker.READ_BACKOFF = (0.02, 0.03)
        self.idle, self.paused, self.resumed = Event(), Event(), Event()
        self.states = []
        self.worker.file_progress_signal.connect(
            lambda p, s, n: self.states.append((p, s)), Qt.DirectConnection)
        self.worker.queue_idle_signal.connect(self.idle.set, Qt.DirectConnection)
        self.worker.storage_signal.connect(
            lambda down: (self.paused if down else self.resumed).set(), Qt.DirectConnection)
        self.addCleanup(self.stop_worker)

    def stop_worker(self):
        self.worker.stop()
        self.assertTrue(self.worker.wait(3000))

    def add(self, name, cfg=None):
        src = self.root / f"{name}.mkv"
        src.write_bytes(b"video")
        self.worker.enqueue(src, cfg, out_dir=self.out)
        return src

    def test_unmount_during_first_of_35_then_retry_in_order(self):
        started = Event()
        attempts = []
        cfg = CompressionConfig(cq_value=29)
        sources = [self.add(i, cfg) for i in range(35)]

        def compress(comp, src, out_dir, progress_cb):
            attempts.append((src, comp.cfg, out_dir))
            if len(attempts) == 1:
                started.set()
                comp.interrupted.wait(2)
                raise InterruptedError()

        with patch.object(VideoCompressor, "compress", compress):
            self.worker.start()
            self.assertTrue(started.wait(2))
            offline = self.root.rename(self.root.with_name("临时离线"))
            self.assertTrue(self.paused.wait(2))
            self.worker.enqueue(sources[0])
            self.worker.force_enqueue(sources[20])
            self.assertTrue(self.worker.is_busy())
            self.assertFalse(self.idle.wait(0.12))
            self.assertEqual(len(attempts), 1)
            offline.rename(self.root)
            self.assertTrue(self.resumed.wait(2))
            self.assertTrue(self.idle.wait(3))
        self.assertEqual(attempts, [(p, cfg, self.out) for p in [sources[0], *sources]])
        self.assertIn((sources[0], FileStatus.OFFLINE), self.states)
        self.assertEqual([p for p, s in self.states if s == FileStatus.COMPLETED], sources)
        self.assertNotIn(FileStatus.FAILED, [s for _, s in self.states])

    def test_disconnected_before_dispatch_cancel_and_stop(self):
        cancelled, pending = self.add(1), self.add(2)
        self.root.rename(self.root.with_name("离线"))
        with patch.object(VideoCompressor, "compress") as compress:
            self.worker.start()
            self.assertTrue(self.paused.wait(2))
            self.assertTrue(self.worker.cancel_queued(cancelled))
            self.assertFalse(self.worker.cancel_queued(cancelled))
            self.assertTrue(self.worker.is_busy())
            self.stop_worker()
            compress.assert_not_called()
        self.assertNotIn((pending, FileStatus.FAILED), self.states)

    def test_parallel_tasks_pause_and_resume_without_duplicates(self):
        self.worker.c_cfg.max_workers = 2
        sources = [self.add(i) for i in range(5)]
        started = [Event(), Event()]
        done = []

        def compress(comp, src, **kwargs):
            i = sources.index(src)
            if i < 2 and not started[i].is_set():
                started[i].set()
                comp.interrupted.wait(2)
                raise InterruptedError()
            done.append(src)

        with patch.object(VideoCompressor, "compress", compress):
            self.worker.start()
            self.assertTrue(all(e.wait(2) for e in started))
            offline = self.root.rename(self.root.with_name("离线"))
            self.assertTrue(self.paused.wait(2))
            self.assertTrue(self.worker.cancel_queued(sources[3]))
            offline.rename(self.root)
            self.assertTrue(self.idle.wait(3))
        self.assertCountEqual(done, [sources[0], sources[1], sources[2], sources[4]])

    def test_brief_read_loss_retries_even_if_root_has_returned(self):
        src = self.add(1)
        with patch.object(VideoCompressor, "compress", side_effect=[
                FileNotFoundError(2, "path not found", str(src)), SourceReadError("I/O"), None]) as encode:
            self.worker.start()
            self.assertTrue(self.idle.wait(2))
        self.assertEqual(encode.call_count, 3)
        self.assertEqual(self.states[-1], (src, FileStatus.COMPLETED))
        self.assertFalse(self.paused.is_set())

    def test_deleted_file_is_bounded_and_codec_errors_are_not_retried(self):
        gone = self.add("gone")
        bad = self.add("codec")
        ok = self.add("ok")
        calls = []

        def compress(src, **kwargs):
            calls.append(src)
            if src == gone:
                raise FileNotFoundError(2, "missing", str(src))
            if src == bad:
                raise RuntimeError("encoder error")

        with patch.object(VideoCompressor, "compress", side_effect=compress):
            self.worker.start()
            self.assertTrue(self.idle.wait(2))
        self.assertEqual(calls, [gone, bad, ok, gone, gone])
        self.assertIn((ok, FileStatus.COMPLETED), self.states)
        self.assertCountEqual([p for p, s in self.states if s == FileStatus.FAILED], [gone, bad])

    def test_interrupted_output_never_looks_complete(self):
        src = self.add("视频")
        comp = VideoCompressor(CompressionConfig(video_codec="copy"), lambda _: None, lambda: False)

        def encode(cmd, *_args):
            Path(cmd[-1]).write_bytes(b"incomplete")
            self.assertFalse(FolderWatcherWorker._has_compressed_output(src, self.out))
            raise SourceReadError("I/O")

        with patch("compressor.probe_duration", return_value=30), patch.object(comp, "_run_encode", encode):
            with self.assertRaises(SourceReadError):
                comp.compress(src, self.out)
        self.assertEqual(list(self.out.iterdir()), [])
        self.assertEqual(src.read_bytes(), b"video")

    def test_no_empty_snapshot_during_outage(self):
        watch = FolderWatcherWorker(WatchConfig(watch_dir=str(self.root), enable_timer=False))
        snapshots = []
        watch.scan_completed_signal.connect(snapshots.append, Qt.DirectConnection)
        with patch.object(watch, "scan_once", side_effect=OSError("已断开")):
            watch.run()
        self.root.rename(self.root.with_name("离线"))
        watch.run()
        self.assertEqual(snapshots, [])


class ServerUpdaterTests(unittest.TestCase):
    def test_123pan_manifest_uses_full_urls(self) -> None:
        import json
        import server_updater as su
        manifest = {"version": "1.2.8", "notes": "n",
                    "archive_url": "https://cdn.example/a/IMM-Compressor-v1.2.8-portable.zip",
                    "checksum_url": "https://cdn.example/a/IMM-Compressor-v1.2.8-portable.zip.sha256"}
        with patch("server_updater._http_get", return_value=json.dumps(manifest).encode()):
            m = su.fetch_manifest(su.DEFAULT_SERVER, su.DEFAULT_CHANNEL)
        self.assertEqual(m["archive_url"], manifest["archive_url"])
        self.assertEqual(m["sha_url"], manifest["checksum_url"])

    def test_default_manifest_is_123pan_direct_link(self) -> None:
        import server_updater as su
        self.assertEqual(
            su.manifest_url(su.DEFAULT_SERVER, su.DEFAULT_CHANNEL),
            "https://1836258598.cdn.123clouddisk.com/1836258598/IMM-%E8%BD%AF%E4%BB%B6/IMM-Compressor/update.json")

    def test_saved_openlist_config_falls_back_to_default(self) -> None:
        import server_updater as su
        with TemporaryDirectory() as d:
            cfg = Path(d) / "update_config.json"
            cfg.write_text('{"server": "http://38.65.91.124:5244", "channel": "/p/x/update.json"}', encoding="utf-8")
            with patch("server_updater.CONFIG_PATH", cfg):
                self.assertEqual(su.load_update_config(), (su.DEFAULT_SERVER, su.DEFAULT_CHANNEL))


@unittest.skipUnless((utils._BIN / "ffmpeg.exe").exists(), "需要 bin/ffmpeg.exe")
class EncodeIntegrationTests(unittest.TestCase):
    """用 bin 里的 ffmpeg 真实编码几秒的合成视频。"""

    def setUp(self) -> None:
        self.temp_dir = TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.logs: list[str] = []

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def make_source(self, name: str, *extra: str) -> Path:
        src = self.root / name
        p = utils.run_cmd([
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=s=320x240:r=15:d=3",
            "-f", "lavfi", "-i", "sine=f=440:d=3",
            "-c:v", "libx264", *extra, "-c:a", "aac", "-shortest", str(src),
        ], timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return src

    def compress(self, src: Path, **cfg) -> Path:
        from compressor import VideoCompressor
        from config import CompressionConfig
        comp = VideoCompressor(CompressionConfig(**cfg), self.logs.append, lambda: False)
        return comp.compress(src, self.root / "out")

    def test_cpu_codec_accepts_nvenc_style_preset(self) -> None:
        src = self.make_source("a.mkv", "-crf", "18")
        dst = self.compress(src, video_codec="libx264", preset="p4", cq_value=30)
        self.assertGreater(utils.probe_duration(dst), 2.5)

    def test_real_ffmpeg_interruption_then_one_complete_output(self):
        src = self.make_source("断线恢复.mkv", "-crf", "18")
        out = self.root / "out"
        cfg = CompressionConfig(video_codec="libx264", output_prefix="", cq_value=32)
        worker = VideoCompressorWorker(cfg, self.root)
        worker.POLL_SECONDS = 0.03
        worker.RECOVERY_SECONDS = 0.1
        down, paused, idle = Event(), Event(), Event()
        states = []
        worker.file_progress_signal.connect(lambda p, s, n: states.append(s), Qt.DirectConnection)
        worker.storage_signal.connect(lambda offline: paused.set() if offline else None, Qt.DirectConnection)
        worker.queue_idle_signal.connect(idle.set, Qt.DirectConnection)
        worker.log_signal.connect(self.logs.append, Qt.DirectConnection)
        build = VideoCompressor.build_command

        def slow_first_encode(comp, *args, **kwargs):
            cmd = build(comp, *args, **kwargs)
            if not paused.is_set():
                cmd.insert(cmd.index("-i"), "-re")
            return cmd

        # 仅模拟挂载状态。编码、终止子进程、清理、重启和时长检查使用真正的 FFmpeg。
        with patch("compression_worker.directory_available", side_effect=lambda _: not down.is_set()), \
                patch.object(VideoCompressor, "build_command", slow_first_encode):
            worker.enqueue(src, out_dir=out)
            worker.start()
            try:
                deadline = time.monotonic() + 10
                while not list(out.glob(".imm-*.part.mp4")) and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(list(out.glob(".imm-*.part.mp4")), self.logs)
                self.assertFalse((out / "断线恢复.mp4").exists())
                down.set()
                self.assertTrue(paused.wait(3))
                down.clear()
                self.assertTrue(idle.wait(15), self.logs)
            finally:
                worker.stop()
                self.assertTrue(worker.wait(3000))
        self.assertIn(FileStatus.OFFLINE, states)
        self.assertNotIn(FileStatus.FAILED, states)
        self.assertEqual(states[-1], FileStatus.COMPLETED)
        self.assertEqual(list(out.iterdir()), [out / "断线恢复.mp4"])
        self.assertGreater(utils.probe_duration(out / "断线恢复.mp4"), 2.5)

    def test_ycgco_tagged_source_is_encoded(self) -> None:
        # 手机投屏(scrcpy)录像常带 ycgco 标记，像素格式转换遇到它会直接失败。
        src = self.make_source("phone.mkv", "-crf", "18",
                               "-bsf:v", "h264_metadata=matrix_coefficients=8")
        self.assertEqual(utils.probe_color_space(src), "ycgco")
        dst = self.compress(src, video_codec="libx264", preset="veryfast", cq_value=30)
        self.assertGreater(utils.probe_duration(dst), 2.5)

    def test_output_larger_than_source_falls_back_to_remux(self) -> None:
        src = self.make_source("tiny.mkv", "-crf", "45")
        dst = self.compress(src, video_codec="libx264", preset="veryfast", cq_value=5)
        # 直接封装只换容器，体积≈源文件（小文件的容器开销可能略大一点）。
        self.assertLess(dst.stat().st_size, src.stat().st_size * 1.1)
        self.assertGreater(utils.probe_duration(dst), 2.5)
        self.assertTrue(any("直接封装" in m for m in self.logs), self.logs)
        self.assertFalse(list((self.root / "out").glob("*.remux.*")))

    def test_crop_keeps_reencoded_output_even_if_larger(self) -> None:
        src = self.make_source("tiny2.mkv", "-crf", "45")
        dst = self.compress(src, video_codec="libx264", preset="veryfast", cq_value=5, extra_top=20)
        self.assertEqual(utils.probe_dimensions(dst), (320, 220))


if __name__ == "__main__":
    unittest.main()
