import copy
import os
import shutil
import struct
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from aiohttp import web

import tests  # noqa: F401
from biliup.app import context
from biliup.common.flv_repair import (
    RepairOutcome,
    is_timestamp_jump_error,
    parse_21588_part_index,
    recover_stale_repair_tmp,
    repair_flv_with_mesio,
    scan_flv_timestamps,
)
from biliup.common.notify import clear_cooldown
from biliup.config import config
from biliup.engine.event import Event
from biliup.engine.upload import UploadBase
from biliup.handler import (
    UPLOAD,
    clear_notified_exhausted_files,
    clear_pending_soft_upload_urls,
    is_unrecoverable_error,
    process_upload,
)
from biliup.web import _validate_configuration_payload


def _build_flv_bytes(tags, *, truncate_tail=0):
    """构造带最小有效 FLV 头与 Tag 序列的二进制数据。"""
    buf = bytearray(b'FLV\x01\x05\x00\x00\x00\x09' + struct.pack('>I', 0))
    for tag_type, ts_ms, payload in tags:
        ts_u32 = ts_ms & 0xFFFFFFFF
        ts_low24 = (ts_u32 & 0xFFFFFF).to_bytes(3, 'big')
        ts_ext = (ts_u32 >> 24) & 0xFF
        data_size = len(payload).to_bytes(3, 'big')
        header = bytes([tag_type]) + data_size + ts_low24 + bytes([ts_ext, 0, 0, 0])
        buf.extend(header)
        buf.extend(payload)
        buf.extend(struct.pack('>I', 11 + len(payload)))
    if truncate_tail > 0:
        del buf[-truncate_tail:]
    return bytes(buf)


class TestFlvRepairAnd21588Recovery(unittest.TestCase):
    def setUp(self):
        clear_cooldown()
        clear_notified_exhausted_files()
        clear_pending_soft_upload_urls()
        UploadBase.reset_last_claimed_videos()
        self._config_snapshot = {
            k: (v if k == 'PluginInfo' else copy.deepcopy(v))
            for k, v in config.data.items()
        }
        self._orig_cwd = os.getcwd()
        self._tmpdir = tempfile.mkdtemp(prefix='biliup_flv_repair_')
        os.chdir(self._tmpdir)

    def tearDown(self):
        os.chdir(self._orig_cwd)
        shutil.rmtree(self._tmpdir, ignore_errors=True)
        for k in list(config.data.keys()):
            if k not in self._config_snapshot:
                config.data.pop(k, None)
        for k, v in self._config_snapshot.items():
            config.data[k] = v
        UploadBase.reset_last_claimed_videos()

    def test_21588_detection_and_part_index_parsing(self):
        web_err = Exception(
            "{'code': 21588, 'message': '2P视频问题：该视频内部存在时间戳跳变，请检查文件并重新压制后再上传。', 'ttl': 1}"
        )
        rust_err = RuntimeError(
            '上传子进程异常退出: ResponseData { code: 21588, data: None, message: "3P视频问题：该视频内部存在时间戳跳变，请检查文件并重新压制后再上传。", ttl: Some(1) }'
        )
        generic_single_err = RuntimeError("code: 21588, 视频内部存在时间戳跳变")
        filename_1080p_err = RuntimeError("1080p_21588_test.flv submit failed: 时间戳跳变")
        non_21588 = RuntimeError("upload clip_21588.flv failed: 502 Bad Gateway")

        self.assertTrue(is_timestamp_jump_error(web_err))
        self.assertTrue(is_timestamp_jump_error(rust_err))
        self.assertTrue(is_timestamp_jump_error(generic_single_err))
        self.assertTrue(is_unrecoverable_error(web_err))
        self.assertTrue(is_unrecoverable_error(rust_err))
        self.assertFalse(is_timestamp_jump_error(non_21588))
        self.assertFalse(is_unrecoverable_error(non_21588))

        self.assertEqual(parse_21588_part_index(web_err, 4), 1)
        self.assertEqual(parse_21588_part_index(rust_err, 4), 2)
        self.assertIsNone(parse_21588_part_index(web_err, 1))  # 2P 超出总分P数 1
        self.assertEqual(parse_21588_part_index(generic_single_err, 1), 0)
        self.assertIsNone(parse_21588_part_index(generic_single_err, 3))
        self.assertIsNone(parse_21588_part_index(filename_1080p_err, 3))

    def test_scan_flv_timestamps_clean_jump_and_truncated(self):
        clean_path = os.path.join(self._tmpdir, 'clean.flv')
        jump_path = os.path.join(self._tmpdir, 'jump.flv')
        trunc_path = os.path.join(self._tmpdir, 'trunc.flv')

        with open(clean_path, 'wb') as f:
            f.write(_build_flv_bytes([(9, 0, b'v0'), (8, 30, b'a0'), (9, 40, b'v1')]))
        with open(jump_path, 'wb') as f:
            f.write(_build_flv_bytes([(9, 0, b'v0'), (9, 5000, b'v1')]))
        with open(trunc_path, 'wb') as f:
            f.write(_build_flv_bytes([(9, 0, b'v0'), (8, 40, b'a0' * 20)], truncate_tail=10))

        s_clean = scan_flv_timestamps(clean_path)
        self.assertTrue(s_clean['valid_header'])
        self.assertTrue(s_clean['eof_clean'])
        self.assertEqual(s_clean['jumps'], [])
        self.assertEqual(s_clean['max_ts'], 40)

        s_jump = scan_flv_timestamps(jump_path)
        self.assertTrue(s_jump['eof_clean'])
        self.assertEqual(len(s_jump['jumps']), 1)

        s_trunc = scan_flv_timestamps(trunc_path)
        self.assertFalse(s_trunc['eof_clean'])

    def test_repair_flv_with_mesio_success_preserves_mtime_and_cleans_tmp(self):
        target = os.path.join(self._tmpdir, 'part2.flv')
        bad_bytes = _build_flv_bytes([(9, 0, b'v0' * 50), (9, 8000, b'v1' * 50)], truncate_tail=5)
        with open(target, 'wb') as f:
            f.write(bad_bytes)
        fixed_mtime_ns = 1700000000_000000000
        os.utime(target, ns=(fixed_mtime_ns, fixed_mtime_ns))

        good_bytes = _build_flv_bytes([(9, 0, b'v0' * 50), (8, 33, b'a0' * 50), (9, 66, b'v1' * 50)])

        class _FakeProc:
            returncode = 0

            def __init__(self, out_dir):
                self.stdout = MagicMock()
                self.stdout.read.return_value = 'ok'
                with open(os.path.join(out_dir, 'part2_p000.flv'), 'wb') as out_f:
                    out_f.write(good_bytes)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def poll(self):
                return 0

        def _fake_popen(cmd, **kwargs):
            out_dir = cmd[cmd.index('-o') + 1]
            return _FakeProc(out_dir)

        with patch('biliup.engine.download._resolve_mesio_binary', return_value='/usr/local/bin/mesio'), \
             patch('biliup.common.flv_repair.shutil.disk_usage', return_value=SimpleNamespace(free=2 * 1024 ** 3)), \
             patch('biliup.common.flv_repair.subprocess.Popen', side_effect=_fake_popen):
            outcome = repair_flv_with_mesio(target, disk_stop_threshold_gb=0.5)

        self.assertEqual(outcome.status, 'repaired')
        self.assertEqual(outcome.replaced_files, [target])
        self.assertEqual(os.stat(target).st_mtime_ns, fixed_mtime_ns)
        self.assertFalse(os.path.exists('.repair_tmp'))
        with open(target, 'rb') as f:
            self.assertEqual(f.read(), good_bytes)

    def test_repair_flv_gate_failure_keeps_original(self):
        target = os.path.join(self._tmpdir, 'part2.flv')
        orig_bytes = _build_flv_bytes([(9, 0, b'v0' * 50), (9, 9000, b'v1' * 50)])
        with open(target, 'wb') as f:
            f.write(orig_bytes)

        still_bad_bytes = _build_flv_bytes([(9, 0, b'v0' * 50), (9, 6000, b'v1' * 50)])

        class _FakeProc:
            returncode = 0

            def __init__(self, out_dir):
                self.stdout = MagicMock()
                self.stdout.read.return_value = 'bad'
                with open(os.path.join(out_dir, 'part2_p000.flv'), 'wb') as out_f:
                    out_f.write(still_bad_bytes)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def poll(self):
                return 0

        with patch('biliup.engine.download._resolve_mesio_binary', return_value='/usr/local/bin/mesio'), \
             patch('biliup.common.flv_repair.shutil.disk_usage', return_value=SimpleNamespace(free=2 * 1024 ** 3)), \
             patch('biliup.common.flv_repair.subprocess.Popen', side_effect=lambda cmd, **kw: _FakeProc(cmd[cmd.index('-o') + 1])):
            outcome = repair_flv_with_mesio(target)

        self.assertEqual(outcome.status, 'repair_failed')
        self.assertFalse(os.path.exists('.repair_tmp'))
        with open(target, 'rb') as f:
            self.assertEqual(f.read(), orig_bytes)

    def test_repair_flv_no_mesio_and_insufficient_disk_statuses(self):
        target = os.path.join(self._tmpdir, 'part2.flv')
        with open(target, 'wb') as f:
            f.write(_build_flv_bytes([(9, 0, b'v0' * 100)]))

        with patch('biliup.engine.download._resolve_mesio_binary', return_value=None):
            no_mesio = repair_flv_with_mesio(target)
        self.assertEqual(no_mesio.status, 'no_mesio')
        self.assertTrue(os.path.exists(target))

        with patch('biliup.engine.download._resolve_mesio_binary', return_value='/usr/local/bin/mesio'), \
             patch('biliup.common.flv_repair.shutil.disk_usage', return_value=SimpleNamespace(free=50 * 1024 * 1024)):
            low_disk = repair_flv_with_mesio(target, disk_stop_threshold_gb=0.5)
        self.assertEqual(low_disk.status, 'insufficient_disk')
        self.assertTrue(os.path.exists(target))

    def test_repair_flv_multi_output_splits_and_pairs_xml(self):
        target = os.path.join(self._tmpdir, 'part2.flv')
        xml_path = os.path.join(self._tmpdir, 'part2.xml')
        with open(target, 'wb') as f:
            f.write(_build_flv_bytes([(9, 0, b'v0' * 100)]))
        with open(xml_path, 'wb') as f:
            f.write(b'<i></i>')
        orig_mtime_ns = 1700000100_000000000
        os.utime(target, ns=(orig_mtime_ns, orig_mtime_ns))

        seg_a = _build_flv_bytes([(9, 0, b'v0' * 60), (9, 33, b'v1' * 60)])
        seg_b = _build_flv_bytes([(9, 0, b'v2' * 60), (9, 33, b'v3' * 60)])

        class _FakeSplitProc:
            returncode = 0

            def __init__(self, out_dir):
                self.stdout = MagicMock()
                self.stdout.read.return_value = 'split ok'
                with open(os.path.join(out_dir, 'part2_p000.flv'), 'wb') as fa:
                    fa.write(seg_a)
                with open(os.path.join(out_dir, 'part2_p001.flv'), 'wb') as fb:
                    fb.write(seg_b)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def poll(self):
                return 0

        with patch('biliup.engine.download._resolve_mesio_binary', return_value='/usr/local/bin/mesio'), \
             patch('biliup.common.flv_repair.shutil.disk_usage', return_value=SimpleNamespace(free=2 * 1024 ** 3)), \
             patch('biliup.common.flv_repair.subprocess.Popen', side_effect=lambda cmd, **kw: _FakeSplitProc(cmd[cmd.index('-o') + 1])):
            outcome = repair_flv_with_mesio(target)

        self.assertEqual(outcome.status, 'repaired')
        self.assertEqual(len(outcome.replaced_files), 2)
        self.assertFalse(os.path.exists(target))
        self.assertFalse(os.path.exists(xml_path))
        self.assertTrue(os.path.exists(outcome.replaced_files[0]))
        self.assertTrue(os.path.exists(outcome.replaced_files[1]))
        first_xml = os.path.splitext(outcome.replaced_files[0])[0] + '.xml'
        self.assertTrue(os.path.exists(first_xml))
        self.assertEqual(os.stat(outcome.replaced_files[0]).st_mtime_ns, orig_mtime_ns)
        self.assertGreater(os.stat(outcome.replaced_files[1]).st_mtime_ns, orig_mtime_ns)

    def test_recover_stale_repair_tmp(self):
        stale_dir = os.path.join(self._tmpdir, '.repair_tmp', 'abc123')
        os.makedirs(stale_dir, exist_ok=True)
        with open(os.path.join(stale_dir, 'partial.flv'), 'wb') as f:
            f.write(b'stale')
        recover_stale_repair_tmp()
        self.assertFalse(os.path.exists('.repair_tmp'))

    @patch('biliup.handler.send_notification')
    @patch('biliup.handler.uploaded')
    @patch('biliup.handler.upload')
    @patch('biliup.handler.UploadBase.file_list')
    @patch('biliup.handler.UploadBase.get_max_upload_count')
    def test_process_upload_21588_disabled_circuits_immediately(
        self, mock_get_count, mock_file_list, mock_upload, mock_uploaded, mock_notify
    ):
        f1 = UploadBase.FileInfo(video='p1.flv', danmaku=None)
        f2 = UploadBase.FileInfo(video='p2.flv', danmaku=None)
        mock_file_list.return_value = [f1, f2]
        mock_get_count.return_value = 0
        config['max_upload_limit'] = 7
        config['auto_repair_flv'] = False
        context['url_upload_count']['http://test.com'] = 0
        context['file_upload_count'] = {'p1.flv': 0, 'p2.flv': 0}
        context['PluginInfo'] = MagicMock()
        context['PluginInfo'].url_status = {'http://test.com': 2}

        def _fail_21588(stream_info, target_files=None):
            UploadBase._claim_state.last_claimed_videos = list(target_files)
            raise Exception("{'code': 21588, 'message': '2P视频问题：该视频内部存在时间戳跳变，请检查文件并重新压制后再上传。'}")

        mock_upload.side_effect = _fail_21588
        process_upload(Event(UPLOAD, ({'name': 'tester', 'url': 'http://test.com', 'title': 't'},)))

        mock_upload.assert_called_once()
        mock_uploaded.assert_not_called()
        self.assertEqual(context['file_upload_count']['p1.flv'], 7)
        self.assertEqual(context['file_upload_count']['p2.flv'], 7)
        mock_notify.assert_called_once()
        self.assertEqual(mock_notify.call_args.kwargs['error_type'], 'unrecoverable_upload_error')
        self.assertIn('21588', mock_notify.call_args.kwargs['content'])
        self.assertNotIn('Cookie', mock_notify.call_args.kwargs['content'])

    @patch('biliup.handler.repair_flv_with_mesio')
    @patch('biliup.handler.send_notification')
    @patch('biliup.handler.uploaded')
    @patch('biliup.handler.upload')
    @patch('biliup.handler.UploadBase.file_list')
    @patch('biliup.handler.UploadBase.get_max_upload_count')
    def test_process_upload_21588_auto_repairs_and_retries_once(
        self, mock_get_count, mock_file_list, mock_upload, mock_uploaded, mock_notify, mock_repair
    ):
        f1 = UploadBase.FileInfo(video='p1.flv', danmaku=None)
        f2 = UploadBase.FileInfo(video='p2.flv', danmaku=None)
        mock_file_list.return_value = [f1, f2]
        mock_get_count.return_value = 0
        config['max_upload_limit'] = 7
        config['auto_repair_flv'] = True
        context['url_upload_count']['http://test.com'] = 0
        context['file_upload_count'] = {'p1.flv': 0, 'p2.flv': 0}
        context['upload_filename'] = []
        context['PluginInfo'] = MagicMock()
        context['PluginInfo'].url_status = {'http://test.com': 2}

        calls = []

        def _upload_side_effect(stream_info, target_files=None):
            calls.append(list(target_files))
            UploadBase._claim_state.last_claimed_videos = list(target_files)
            if len(calls) == 1:
                raise Exception("{'code': 21588, 'message': '2P视频问题：该视频内部存在时间戳跳变，请检查文件并重新压制后再上传。'}")
            return [f1, f2]

        mock_upload.side_effect = _upload_side_effect
        mock_repair.return_value = RepairOutcome(status='repaired', replaced_files=['p2.flv'])

        process_upload(Event(UPLOAD, ({'name': 'tester', 'url': 'http://test.com', 'title': 't'},)))

        self.assertEqual(len(calls), 2)
        mock_repair.assert_called_once()
        self.assertEqual(mock_repair.call_args.args[0], 'p2.flv')
        mock_uploaded.assert_called_once()
        mock_notify.assert_not_called()
        self.assertEqual(context['upload_filename'], [])

    @patch('biliup.handler.repair_flv_with_mesio')
    @patch('biliup.handler.send_notification')
    @patch('biliup.handler.uploaded')
    @patch('biliup.handler.upload')
    @patch('biliup.handler.UploadBase.file_list')
    @patch('biliup.handler.UploadBase.get_max_upload_count')
    def test_process_upload_21588_still_fails_after_repair_circuits_without_loop(
        self, mock_get_count, mock_file_list, mock_upload, mock_uploaded, mock_notify, mock_repair
    ):
        f1 = UploadBase.FileInfo(video='p1.flv', danmaku=None)
        f2 = UploadBase.FileInfo(video='p2.flv', danmaku=None)
        mock_file_list.return_value = [f1, f2]
        mock_get_count.return_value = 0
        config['max_upload_limit'] = 7
        config['auto_repair_flv'] = True
        context['url_upload_count']['http://test.com'] = 0
        context['file_upload_count'] = {'p1.flv': 0, 'p2.flv': 0}
        context['PluginInfo'] = MagicMock()
        context['PluginInfo'].url_status = {'http://test.com': 2}

        def _always_21588(stream_info, target_files=None):
            UploadBase._claim_state.last_claimed_videos = list(target_files)
            raise Exception("{'code': 21588, 'message': '2P视频问题：该视频内部存在时间戳跳变'}")

        mock_upload.side_effect = _always_21588
        mock_repair.return_value = RepairOutcome(status='repaired', replaced_files=['p2.flv'])

        process_upload(Event(UPLOAD, ({'name': 'tester', 'url': 'http://test.com', 'title': 't'},)))

        self.assertEqual(mock_upload.call_count, 2)
        mock_repair.assert_called_once()
        mock_uploaded.assert_not_called()
        self.assertEqual(context['file_upload_count']['p1.flv'], 7)
        self.assertEqual(context['file_upload_count']['p2.flv'], 7)
        mock_notify.assert_called_once()
        self.assertEqual(mock_notify.call_args.kwargs['error_type'], 'unrecoverable_upload_error')

    @patch('biliup.handler.repair_flv_with_mesio')
    @patch('biliup.handler.send_notification')
    @patch('biliup.handler.uploaded')
    @patch('biliup.handler.upload')
    @patch('biliup.handler.UploadBase.file_list')
    @patch('biliup.handler.UploadBase.get_max_upload_count')
    def test_process_upload_21588_low_disk_deletes_corrupt_part_and_uploads_remaining(
        self, mock_get_count, mock_file_list, mock_upload, mock_uploaded, mock_notify, mock_repair
    ):
        for fname in ('p1.flv', 'p2.flv', 'p2.xml', 'p3.flv'):
            with open(fname, 'wb') as f:
                f.write(b'dummy')

        f1 = UploadBase.FileInfo(video='p1.flv', danmaku=None)
        f2 = UploadBase.FileInfo(video='p2.flv', danmaku='p2.xml')
        f3 = UploadBase.FileInfo(video='p3.flv', danmaku=None)
        mock_file_list.return_value = [f1, f2, f3]
        mock_get_count.return_value = 0
        config['max_upload_limit'] = 7
        config['auto_repair_flv'] = True
        context['url_upload_count']['http://test.com'] = 0
        context['file_upload_count'] = {'p1.flv': 0, 'p2.flv': 0, 'p3.flv': 0}
        context['PluginInfo'] = MagicMock()
        context['PluginInfo'].url_status = {'http://test.com': 2}

        calls = []

        def _upload_side_effect(stream_info, target_files=None):
            calls.append(list(target_files))
            UploadBase._claim_state.last_claimed_videos = list(target_files)
            if len(calls) == 1:
                raise Exception("{'code': 21588, 'message': '2P视频问题：该视频内部存在时间戳跳变'}")
            return [f1, f3]

        mock_upload.side_effect = _upload_side_effect
        mock_repair.return_value = RepairOutcome(
            status='insufficient_disk',
            reason='磁盘剩余空间不足',
        )

        process_upload(Event(UPLOAD, ({'name': 'tester', 'url': 'http://test.com', 'title': 't'},)))

        self.assertEqual(calls, [['p1.flv', 'p2.flv', 'p3.flv'], ['p1.flv', 'p3.flv']])
        self.assertFalse(os.path.exists('p2.flv'))
        self.assertFalse(os.path.exists('p2.xml'))
        self.assertTrue(os.path.exists('p1.flv'))
        self.assertTrue(os.path.exists('p3.flv'))
        mock_uploaded.assert_called_once()
        mock_notify.assert_called_once()
        self.assertEqual(mock_notify.call_args.kwargs['error_type'], 'low_disk_corrupt_part_deleted')

    @patch('biliup.handler.repair_flv_with_mesio')
    @patch('biliup.handler.send_notification')
    @patch('biliup.handler.uploaded')
    @patch('biliup.handler.upload')
    @patch('biliup.handler.UploadBase.file_list')
    @patch('biliup.handler.UploadBase.get_max_upload_count')
    def test_process_upload_21588_low_disk_single_part_deletes_and_stops_cleanly(
        self, mock_get_count, mock_file_list, mock_upload, mock_uploaded, mock_notify, mock_repair
    ):
        for fname in ('p1.flv', 'p1.xml'):
            with open(fname, 'wb') as f:
                f.write(b'dummy')

        f1 = UploadBase.FileInfo(video='p1.flv', danmaku='p1.xml')
        mock_file_list.return_value = [f1]
        mock_get_count.return_value = 0
        config['max_upload_limit'] = 7
        config['auto_repair_flv'] = True
        context['url_upload_count']['http://test.com'] = 0
        context['file_upload_count'] = {'p1.flv': 0}
        context['PluginInfo'] = MagicMock()
        context['PluginInfo'].url_status = {'http://test.com': 2}

        def _upload_fail(stream_info, target_files=None):
            UploadBase._claim_state.last_claimed_videos = list(target_files)
            raise Exception("{'code': 21588, 'message': '视频内部存在时间戳跳变'}")

        mock_upload.side_effect = _upload_fail
        mock_repair.return_value = RepairOutcome(status='insufficient_disk', reason='磁盘剩余空间不足')

        process_upload(Event(UPLOAD, ({'name': 'tester', 'url': 'http://test.com', 'title': 't'},)))

        mock_upload.assert_called_once()
        self.assertFalse(os.path.exists('p1.flv'))
        self.assertFalse(os.path.exists('p1.xml'))
        mock_uploaded.assert_not_called()
        mock_notify.assert_called_once()
        self.assertEqual(mock_notify.call_args.kwargs['error_type'], 'low_disk_corrupt_part_deleted')

    @patch('biliup.handler.repair_flv_with_mesio')
    @patch('biliup.handler.send_notification')
    @patch('biliup.handler.uploaded')
    @patch('biliup.handler.upload')
    @patch('biliup.handler.UploadBase.file_list')
    @patch('biliup.handler.UploadBase.get_max_upload_count')
    def test_process_upload_21588_ambiguous_multi_part_keeps_all_files(
        self, mock_get_count, mock_file_list, mock_upload, mock_uploaded, mock_notify, mock_repair
    ):
        for fname in ('p1.flv', 'p2.flv'):
            with open(fname, 'wb') as f:
                f.write(b'dummy')
        f1 = UploadBase.FileInfo(video='p1.flv', danmaku=None)
        f2 = UploadBase.FileInfo(video='p2.flv', danmaku=None)
        mock_file_list.return_value = [f1, f2]
        mock_get_count.return_value = 0
        config['max_upload_limit'] = 7
        config['auto_repair_flv'] = True
        context['url_upload_count']['http://test.com'] = 0
        context['file_upload_count'] = {'p1.flv': 0, 'p2.flv': 0}
        context['PluginInfo'] = MagicMock()
        context['PluginInfo'].url_status = {'http://test.com': 2}

        def _ambiguous_fail(stream_info, target_files=None):
            UploadBase._claim_state.last_claimed_videos = list(target_files)
            raise Exception("{'code': 21588, 'message': '视频内部存在时间戳跳变'}")

        mock_upload.side_effect = _ambiguous_fail
        process_upload(Event(UPLOAD, ({'name': 'tester', 'url': 'http://test.com', 'title': 't'},)))

        mock_repair.assert_not_called()
        self.assertTrue(os.path.exists('p1.flv'))
        self.assertTrue(os.path.exists('p2.flv'))
        mock_uploaded.assert_not_called()
        self.assertEqual(context['file_upload_count']['p1.flv'], 7)
        self.assertEqual(context['file_upload_count']['p2.flv'], 7)
        mock_notify.assert_called_once()
        self.assertEqual(mock_notify.call_args.kwargs['error_type'], 'unrecoverable_upload_error')

    def test_upload_base_start_preserves_allowed_files_order_despite_new_birth_order(self):
        class _DummyUpload(UploadBase):
            def upload(self, file_list):
                return file_list

        f1 = UploadBase.FileInfo(video='p1.flv', danmaku=None)
        f2 = UploadBase.FileInfo(video='p2.flv', danmaku=None)
        f3 = UploadBase.FileInfo(video='p3.flv', danmaku=None)
        up = _DummyUpload('tester', {'format_title': 't'})
        context['upload_filename'] = []
        # 即使重新扫描目录时因新建文件 birth time 变成 [p1, p3, p2]，也必须按 allowed_files 顺序上传
        with patch.object(UploadBase, 'file_list', return_value=[f1, f3, f2]):
            res = up.start(allowed_files=['p1.flv', 'p2.flv', 'p3.flv'])
        self.assertEqual([item.video for item in res], ['p1.flv', 'p2.flv', 'p3.flv'])
        self.assertEqual(up.last_claimed_videos, ['p1.flv', 'p2.flv', 'p3.flv'])

    def test_repair_flv_multi_output_rolls_back_if_db_sync_fails(self):
        target = os.path.join(self._tmpdir, 'part2.flv')
        orig_bytes = _build_flv_bytes([(9, 0, b'v0' * 100)])
        with open(target, 'wb') as f:
            f.write(orig_bytes)

        seg_a = _build_flv_bytes([(9, 0, b'v0' * 60), (9, 33, b'v1' * 60)])
        seg_b = _build_flv_bytes([(9, 0, b'v2' * 60), (9, 33, b'v3' * 60)])

        class _FakeSplitProc:
            returncode = 0

            def __init__(self, out_dir):
                self.stdout = MagicMock()
                self.stdout.read.return_value = 'split ok'
                with open(os.path.join(out_dir, 'part2_p000.flv'), 'wb') as fa:
                    fa.write(seg_a)
                with open(os.path.join(out_dir, 'part2_p001.flv'), 'wb') as fb:
                    fb.write(seg_b)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def poll(self):
                return 0

        with patch('biliup.engine.download._resolve_mesio_binary', return_value='/usr/local/bin/mesio'), \
             patch('biliup.common.flv_repair.shutil.disk_usage', return_value=SimpleNamespace(free=2 * 1024 ** 3)), \
             patch('biliup.common.flv_repair.subprocess.Popen', side_effect=lambda cmd, **kw: _FakeSplitProc(cmd[cmd.index('-o') + 1])), \
             patch('biliup.common.flv_repair._sync_db_split_files', side_effect=RuntimeError('db locked')):
            outcome = repair_flv_with_mesio(target)

        self.assertEqual(outcome.status, 'repair_failed')
        self.assertTrue(os.path.exists(target))
        with open(target, 'rb') as f:
            self.assertEqual(f.read(), orig_bytes)
        self.assertFalse(os.path.exists(os.path.join(self._tmpdir, 'part2_repaired_p000.flv')))
        self.assertFalse(os.path.exists(os.path.join(self._tmpdir, 'part2_repaired_p001.flv')))

    def test_sync_db_split_files_handles_missing_table_and_updates_filelist_rows(self):
        from datetime import datetime
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from biliup.common.flv_repair import _sync_db_split_files
        from biliup.database.models import BaseModel, FileList, StreamerInfo

        # 1. 空表/未初始化库安全放行
        empty_engine = create_engine('sqlite:///:memory:')
        empty_session = sessionmaker(bind=empty_engine, autocommit=False)
        with patch('biliup.database.db.SessionLocal', empty_session):
            self.assertTrue(_sync_db_split_files('part2.flv', ['part2_repaired_p000.flv']))
        empty_engine.dispose()

        # 2. 已登记 FileList 行时准确替换为多段新文件名
        engine = create_engine('sqlite:///:memory:')
        BaseModel.metadata.create_all(engine)
        test_session = sessionmaker(bind=engine, autocommit=False)
        with test_session() as db:
            si = StreamerInfo(name='tester', url='https://live.test/1', title='t', date=datetime.now(), live_cover_path='')
            db.add(si)
            db.flush()
            db.add(FileList(file='part2.flv', streamer_info_id=si.id))
            db.commit()

        with patch('biliup.database.db.SessionLocal', test_session):
            self.assertTrue(
                _sync_db_split_files(
                    'part2.flv',
                    ['part2_repaired_p000.flv', 'part2_repaired_p001.flv'],
                )
            )
        with test_session() as db:
            names = [row.file for row in db.query(FileList).all()]
        self.assertEqual(names, ['part2_repaired_p000.flv', 'part2_repaired_p001.flv'])
        engine.dispose()

    @patch('biliup.handler.repair_flv_with_mesio')
    @patch('biliup.handler.send_notification')
    @patch('biliup.handler.uploaded')
    @patch('biliup.handler.upload')
    @patch('biliup.handler.UploadBase.file_list')
    @patch('biliup.handler.UploadBase.get_max_upload_count')
    def test_process_upload_21588_defers_when_upload_filename_already_claimed(
        self, mock_get_count, mock_file_list, mock_upload, mock_uploaded, mock_notify, mock_repair
    ):
        f1 = UploadBase.FileInfo(video='p1.flv', danmaku=None)
        f2 = UploadBase.FileInfo(video='p2.flv', danmaku=None)
        mock_file_list.return_value = [f1, f2]
        mock_get_count.return_value = 0
        config['max_upload_limit'] = 7
        config['auto_repair_flv'] = True
        context['url_upload_count']['http://test.com'] = 0
        context['file_upload_count'] = {'p1.flv': 1, 'p2.flv': 1}
        context['upload_filename'] = ['p2']  # 模拟手动上传正在占用 p2
        context['PluginInfo'] = MagicMock()
        context['PluginInfo'].url_status = {'http://test.com': 2}

        def _fail_21588(stream_info, target_files=None):
            UploadBase._claim_state.last_claimed_videos = list(target_files)
            raise Exception("{'code': 21588, 'message': '2P视频问题：该视频内部存在时间戳跳变'}")

        mock_upload.side_effect = _fail_21588
        process_upload(Event(UPLOAD, ({'name': 'tester', 'url': 'http://test.com', 'title': 't'},)))

        mock_repair.assert_not_called()
        mock_notify.assert_not_called()
        mock_uploaded.assert_not_called()
        self.assertEqual(context['file_upload_count']['p1.flv'], 0)
        self.assertEqual(context['file_upload_count']['p2.flv'], 0)
        self.assertEqual(context['upload_filename'], ['p2'])
        context['upload_filename'] = []

    @patch('biliup.handler.repair_flv_with_mesio')
    @patch('biliup.handler.send_notification')
    @patch('biliup.handler.uploaded')
    @patch('biliup.handler.upload')
    @patch('biliup.handler.UploadBase.file_list')
    @patch('biliup.handler.UploadBase.get_max_upload_count')
    def test_process_upload_21588_low_disk_delete_failure_keeps_exhausted(
        self, mock_get_count, mock_file_list, mock_upload, mock_uploaded, mock_notify, mock_repair
    ):
        for fname in ('p1.flv', 'p2.flv', 'p2.xml'):
            with open(fname, 'wb') as f:
                f.write(b'dummy')
        f1 = UploadBase.FileInfo(video='p1.flv', danmaku=None)
        f2 = UploadBase.FileInfo(video='p2.flv', danmaku='p2.xml')
        mock_file_list.return_value = [f1, f2]
        mock_get_count.return_value = 0
        config['max_upload_limit'] = 7
        config['auto_repair_flv'] = True
        context['url_upload_count']['http://test.com'] = 0
        context['file_upload_count'] = {'p1.flv': 0, 'p2.flv': 0}
        context['upload_filename'] = []
        context['PluginInfo'] = MagicMock()
        context['PluginInfo'].url_status = {'http://test.com': 2}

        def _fail_21588(stream_info, target_files=None):
            UploadBase._claim_state.last_claimed_videos = list(target_files)
            raise Exception("{'code': 21588, 'message': '2P视频问题：该视频内部存在时间戳跳变'}")

        mock_upload.side_effect = _fail_21588
        mock_repair.return_value = RepairOutcome(status='insufficient_disk', reason='磁盘剩余空间不足')

        with patch('biliup.handler.os.remove', side_effect=PermissionError('locked')):
            process_upload(Event(UPLOAD, ({'name': 'tester', 'url': 'http://test.com', 'title': 't'},)))

        self.assertTrue(os.path.exists('p2.flv'))
        self.assertTrue(os.path.exists('p2.xml'))
        self.assertEqual(context['file_upload_count']['p1.flv'], 7)
        self.assertEqual(context['file_upload_count']['p2.flv'], 7)
        mock_notify.assert_called_once()
        self.assertEqual(mock_notify.call_args.kwargs['error_type'], 'unrecoverable_upload_error')

    @patch('biliup.handler.repair_flv_with_mesio')
    @patch('biliup.handler.send_notification')
    @patch('biliup.handler.uploaded')
    @patch('biliup.handler.upload')
    @patch('biliup.handler.UploadBase.file_list')
    @patch('biliup.handler.UploadBase.get_max_upload_count')
    def test_process_upload_21588_shutdown_during_repair_rolls_back_without_alert(
        self, mock_get_count, mock_file_list, mock_upload, mock_uploaded, mock_notify, mock_repair
    ):
        import biliup.handler as handler_mod

        f1 = UploadBase.FileInfo(video='p1.flv', danmaku=None)
        mock_file_list.return_value = [f1]
        mock_get_count.return_value = 0
        config['max_upload_limit'] = 7
        config['auto_repair_flv'] = True
        context['url_upload_count']['http://test.com'] = 0
        context['file_upload_count'] = {'p1.flv': 1}
        context['upload_filename'] = []
        context['PluginInfo'] = MagicMock()
        context['PluginInfo'].url_status = {'http://test.com': 2}

        def _fail_21588(stream_info, target_files=None):
            UploadBase._claim_state.last_claimed_videos = list(target_files)
            raise Exception("{'code': 21588, 'message': '视频内部存在时间戳跳变'}")

        def _repair_interrupted(*args, **kwargs):
            handler_mod.request_upload_shutdown()
            return RepairOutcome(status='repair_failed', reason='收到停机信号，中止 FLV 修复')

        mock_upload.side_effect = _fail_21588
        mock_repair.side_effect = _repair_interrupted
        try:
            process_upload(Event(UPLOAD, ({'name': 'tester', 'url': 'http://test.com', 'title': 't'},)))
        finally:
            handler_mod.reset_upload_shutdown()

        mock_notify.assert_not_called()
        mock_uploaded.assert_not_called()
        self.assertEqual(context['file_upload_count']['p1.flv'], 0)

    @patch('biliup.handler.repair_flv_with_mesio')
    @patch('biliup.handler.send_notification')
    @patch('biliup.handler.uploaded')
    @patch('biliup.handler.upload')
    @patch('biliup.handler.UploadBase.file_list')
    @patch('biliup.handler.UploadBase.get_max_upload_count')
    def test_process_upload_21588_does_not_re_repair_same_file_across_events(
        self, mock_get_count, mock_file_list, mock_upload, mock_uploaded, mock_notify, mock_repair
    ):
        f1 = UploadBase.FileInfo(video='p1.flv', danmaku=None)
        f2 = UploadBase.FileInfo(video='p2.flv', danmaku=None)
        mock_file_list.return_value = [f1, f2]
        mock_get_count.return_value = 0
        config['max_upload_limit'] = 7
        config['auto_repair_flv'] = True
        context['url_upload_count']['http://test.com'] = 0
        context['file_upload_count'] = {'p1.flv': 0, 'p2.flv': 0}
        context['upload_filename'] = []
        context['PluginInfo'] = MagicMock()
        context['PluginInfo'].url_status = {'http://test.com': 2}

        calls = []

        def _upload_side_effect(stream_info, target_files=None):
            calls.append(len(calls) + 1)
            UploadBase._claim_state.last_claimed_videos = list(target_files)
            if len(calls) == 2:
                # 修复后的立即重试遇临时 502（可恢复网络抖动）
                raise ConnectionResetError('502 Bad Gateway')
            raise Exception("{'code': 21588, 'message': '2P视频问题：该视频内部存在时间戳跳变'}")

        mock_upload.side_effect = _upload_side_effect
        mock_repair.return_value = RepairOutcome(status='repaired', replaced_files=['p2.flv'])

        # 第一次事件：21588 -> 修复 -> 重试遇 502（不丢弃已修文件，正常回落）
        process_upload(Event(UPLOAD, ({'name': 'tester', 'url': 'http://test.com', 'title': 't'},)))
        mock_repair.assert_called_once()
        self.assertLess(context['file_upload_count']['p2.flv'], 7)
        mock_notify.assert_not_called()

        # 第二次事件：再次遇 21588，绝不会再次修复，直接熔断并告警
        process_upload(Event(UPLOAD, ({'name': 'tester', 'url': 'http://test.com', 'title': 't'},)))
        mock_repair.assert_called_once()
        self.assertEqual(context['file_upload_count']['p1.flv'], 7)
        self.assertEqual(context['file_upload_count']['p2.flv'], 7)
        mock_notify.assert_called_once()
        self.assertEqual(mock_notify.call_args.kwargs['error_type'], 'unrecoverable_upload_error')

    def test_validate_configuration_payload_auto_repair_flv(self):
        d1 = {'auto_repair_flv': True}
        _validate_configuration_payload(d1)
        self.assertIs(d1['auto_repair_flv'], True)

        d2 = {'auto_repair_flv': 'true'}
        _validate_configuration_payload(d2)
        self.assertIs(d2['auto_repair_flv'], True)

        d3 = {'auto_repair_flv': 'false'}
        _validate_configuration_payload(d3)
        self.assertIs(d3['auto_repair_flv'], False)

        with self.assertRaises(web.HTTPBadRequest):
            _validate_configuration_payload({'auto_repair_flv': 'maybe'})
