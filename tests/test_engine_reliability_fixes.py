import asyncio
import copy
import errno
import os
import queue
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from biliup.config import config
from biliup.database.models import BaseModel


def _bootstrap_biliup():
    orig_get_running_loop = asyncio.get_running_loop
    temp_loop = asyncio.new_event_loop()

    def _safe_get_running_loop():
        try:
            return orig_get_running_loop()
        except RuntimeError:
            return temp_loop

    asyncio.get_running_loop = _safe_get_running_loop
    try:
        if 'streamers' not in config:
            config['streamers'] = {}
        import biliup.app as app_mod
        import biliup.database.db as db_mod
        import biliup.downloader as downloader_mod
        import biliup.engine.download as download_mod
        import biliup.handler as handler_mod
        import biliup.plugins.bilibili as bilibili_mod
        import biliup.plugins.youtube as youtube_mod
        import biliup.web as web_mod
        from biliup.common.notify import clear_cooldown as clear_notify_cooldown
        from biliup.engine.event import Event
        from biliup.engine.upload import UploadBase

        return (
            app_mod,
            db_mod,
            downloader_mod,
            download_mod,
            handler_mod,
            bilibili_mod,
            youtube_mod,
            web_mod,
            clear_notify_cooldown,
            Event,
            UploadBase,
        )
    finally:
        asyncio.get_running_loop = orig_get_running_loop
        temp_loop.close()


(
    app_mod,
    db_mod,
    downloader_mod,
    download_mod,
    handler_mod,
    bilibili_mod,
    youtube_mod,
    web_mod,
    clear_notify_cooldown,
    Event,
    UploadBase,
) = _bootstrap_biliup()


class _FakeStdout:
    def __init__(self, on_eof=None):
        self._queue = queue.Queue()
        self.closed = False
        self._on_eof = on_eof
        self.eof_reached = False

    def push(self, data: bytes):
        self._queue.put(data)

    def push_eof(self):
        self._queue.put(b'')

    def readline(self):
        if self.closed:
            return b''
        item = self._queue.get()
        if item is None or item == b'':
            self.eof_reached = True
            if self._on_eof is not None:
                self._on_eof()
            return b''
        return item

    def close(self):
        self.closed = True
        self._queue.put(b'')


class _FakeSubprocess:
    def __init__(self, cmd, *, returncode=0, on_poll=None, on_terminate=None, on_kill=None, on_signal=None):
        self.cmd = list(cmd)
        self.returncode = None
        self._final_returncode = returncode
        self._on_poll = on_poll
        self._on_terminate = on_terminate
        self._on_kill = on_kill
        self._on_signal = on_signal
        self.terminated = False
        self.killed = False
        self.signals = []
        self.pid = 45678
        self.stdout = _FakeStdout(on_eof=self._handle_stdout_eof)

    def _handle_stdout_eof(self):
        if self._on_poll is None and self.returncode is None:
            self.returncode = self._final_returncode

    def poll(self):
        if self._on_poll is not None:
            res = self._on_poll(self)
            if res is not None:
                self.returncode = res
        elif self.stdout.eof_reached and self.returncode is None:
            self.returncode = self._final_returncode
        return self.returncode

    def send_signal(self, sig):
        self.signals.append(sig)
        if self._on_signal is not None:
            self._on_signal(self, sig)

    def terminate(self):
        self.terminated = True
        if self._on_terminate is not None:
            self._on_terminate(self)
        elif self.returncode is None:
            self.returncode = self._final_returncode
            self.stdout.push_eof()

    def kill(self):
        self.killed = True
        if self._on_kill is not None:
            self._on_kill(self)
        elif self.returncode is None:
            self.returncode = -9
            self.stdout.push_eof()

    def wait(self, timeout=None):
        if self.returncode is None:
            self.returncode = self._final_returncode
        return self.returncode

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


def _make_bili_room_resp(live_status=1, room_id=88001, live_start_time=1000):
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {
        'code': 0,
        'data': {
            'room_info': {
                'live_status': live_status,
                'cover': 'https://img.example/cover.jpg',
                'title': '测试直播间标题',
                'room_id': room_id,
                'uid': 42,
                'live_start_time': live_start_time,
                'special_type': 0,
            }
        },
    }
    return resp


class TestEngineReliabilityFixes(unittest.TestCase):
    def setUp(self):
        self._orig_cwd = os.getcwd()
        self._tmpdir = tempfile.TemporaryDirectory()
        os.chdir(self._tmpdir.name)
        self._config_snapshot = {
            k: (v if k == 'PluginInfo' else copy.deepcopy(v))
            for k, v in config.data.items()
        }
        self._penalty_snapshot = copy.deepcopy(bilibili_mod._BILIUP_PENALTY_STATE)
        self._plugin_info_snapshot = app_mod.context.get('PluginInfo')
        self._url_upload_snapshot = copy.deepcopy(app_mod.context.get('url_upload_count', {}))
        self._file_upload_snapshot = copy.deepcopy(app_mod.context.get('file_upload_count', {}))

        download_mod.clear_disk_full_cooldown()
        clear_notify_cooldown()
        handler_mod.clear_pending_soft_upload_urls()
        UploadBase.reset_last_claimed_videos()
        bilibili_mod._BILIUP_PENALTY_STATE.clear()
        config.data.clear()
        config.data.update({
            'streamers': {},
            'url_upload_count': {},
            'upload_filename': [],
            'file_upload_count': {},
            'sync_downloader_map': {},
        })
        app_mod.context['url_upload_count'] = {}
        app_mod.context['file_upload_count'] = {}

        db_file = os.path.join(self._tmpdir.name, 'test_reliability.sqlite3')
        self._engine = create_engine(f'sqlite:///{db_file}', connect_args={'check_same_thread': False})
        BaseModel.metadata.create_all(self._engine)
        self._TestSession = sessionmaker(bind=self._engine, autocommit=False)

    def tearDown(self):
        download_mod.clear_disk_full_cooldown()
        clear_notify_cooldown()
        handler_mod.clear_pending_soft_upload_urls()
        UploadBase.reset_last_claimed_videos()
        self._engine.dispose()
        os.chdir(self._orig_cwd)
        self._tmpdir.cleanup()
        bilibili_mod._BILIUP_PENALTY_STATE.clear()
        bilibili_mod._BILIUP_PENALTY_STATE.update(self._penalty_snapshot)
        if self._plugin_info_snapshot is not None:
            app_mod.context['PluginInfo'] = self._plugin_info_snapshot
        else:
            app_mod.context.pop('PluginInfo', None)
        app_mod.context['url_upload_count'] = self._url_upload_snapshot
        app_mod.context['file_upload_count'] = self._file_upload_snapshot
        config.data.clear()
        config.data.update(self._config_snapshot)

    def _run_with_bg_loop(self, fn):
        bg_loop = asyncio.new_event_loop()
        bg_thread = threading.Thread(target=bg_loop.run_forever, daemon=True)
        bg_thread.start()
        try:
            with patch.object(download_mod, 'loop', bg_loop), \
                    patch('biliup.engine.download.SessionLocal', self._TestSession):
                return fn()
        finally:
            bg_loop.call_soon_threadsafe(bg_loop.stop)
            bg_thread.join(timeout=2)
            bg_loop.close()

    # ------------------------------------------------------------------
    # 问题 #10：磁盘写满（ENOSPC / EFBIG）立即止损、不升级惩罚期、残片过滤、冷却期
    # ------------------------------------------------------------------
    def test_is_disk_full_error_detection_matrix(self):
        for msg in (
            'av_interleaved_write_frame(): No space left on device',
            'ERROR writing trailer: File too large',
            'writer failed with ENOSPC while flushing segment',
            'write failed: EFBIG',
            'There is not enough space on the disk.',
            'DISK FULL during write',
        ):
            self.assertTrue(download_mod._is_disk_full_error(msg), f'expected True for {msg!r}')

        self.assertTrue(download_mod._is_disk_full_error(OSError(errno.ENOSPC, 'no space')))
        self.assertTrue(download_mod._is_disk_full_error(OSError(errno.EFBIG, 'file too large')))
        wrapped = RuntimeError('outer failure')
        wrapped.__cause__ = OSError(errno.ENOSPC, 'inner enospc')
        self.assertTrue(download_mod._is_disk_full_error(wrapped))

        self.assertFalse(download_mod._is_disk_full_error(None))
        self.assertFalse(download_mod._is_disk_full_error('502 Bad Gateway'))
        self.assertFalse(download_mod._is_disk_full_error(PermissionError(errno.EACCES, 'denied')))

    def test_ffmpeg_disk_full_stop_loss_penalty_isolation_fragment_filter_and_cooldown(self):
        # 场景 A：No space left on device + 极小残片 (200B < MIN_VALID_MEDIA_BYTES)
        # 验证：不重试、删除极小残片不入库、发 disk_full_write_error 告警、disk_soft_triggered=True、
        # 会话内与跨会话均不升级 B 站惩罚期、冷却期内 should_record() 返回 False
        stream_ok = {
            10000: {'tx': {'url': {'host': 'https://tx.cdn', 'base_url': '/live.flv?', 'extra': 'cdn=tx'}}}
        }
        bili = bilibili_mod.Bililive('bili_enospc', 'https://live.bilibili.com/88001')
        bili.downloader = 'ffmpeg'
        bili.filename_prefix = 'enospc_small'
        bili.danmaku = MagicMock()

        def fake_ffmpeg_enospc(cmd, **kwargs):
            part_path = cmd[-1]
            with open(part_path, 'wb') as f:
                f.write(b'X' * 200)  # < 1024B 无效残片
            proc = _FakeSubprocess(cmd, returncode=1)
            proc.stdout.push(b'av_interleaved_write_frame(): No space left on device\n')
            proc.stdout.push_eof()
            return proc

        get_mock = AsyncMock(return_value=_make_bili_room_resp(room_id=88001))
        with patch.object(bilibili_mod.wbi, 'sign'), \
                patch.object(bilibili_mod.wbi, 'key', 'test_wbi_key'), \
                patch.object(bilibili_mod.client, 'get', new=get_mock), \
                patch.object(bili, 'update_wbi', new=AsyncMock()), \
                patch.object(bili, 'check_login_status', new=AsyncMock(return_value=1)), \
                patch.object(bili, 'aget_stream', new=AsyncMock(return_value=stream_ok)) as mock_aget, \
                patch('biliup.engine.download.shutil.which', return_value='/usr/bin/ffmpeg'), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=fake_ffmpeg_enospc), \
                patch('biliup.common.notify.send_notification') as mock_notify, \
                patch.object(bili._stop_event, 'wait', return_value=False) as mock_wait:
            stream_info = self._run_with_bg_loop(bili.start)

        # 不进入 4 次会话内重试
        self.assertEqual(mock_aget.await_count, 1)
        mock_wait.assert_not_called()
        self.assertFalse(bili._retryable_failure)
        self.assertTrue(stream_info['disk_soft_triggered'])

        # 极小残片与 .part 被清理，未更名也不入库
        self.assertFalse(os.path.exists('enospc_small.flv.part'))
        self.assertFalse(os.path.exists('enospc_small.flv'))
        with self._TestSession() as db:
            self.assertEqual(db_mod.get_file_list(db, bili.database_row_id), [])

        # 发送磁盘满专属告警
        mock_notify.assert_called_once()
        self.assertEqual(mock_notify.call_args.kwargs['error_type'], 'disk_full_write_error')

        # 惩罚期时间戳被回滚，level 保持 0
        self.assertEqual(bilibili_mod._BILIUP_PENALTY_STATE['88001']['level'], 0)
        self.assertEqual(bilibili_mod._BILIUP_PENALTY_STATE['88001']['last_time'], 0)

        # 冷却期内 should_record() 返回 False，防止外层轮询立刻复录
        self.assertFalse(bili.should_record())

        # 跨会话验证：即使新建 Bililive 实例并在 600s 内发起下一轮拉流，惩罚等级仍保持 Level 0
        download_mod.clear_disk_full_cooldown()
        self.assertTrue(bili.should_record())
        bili_next = bilibili_mod.Bililive('bili_enospc', 'https://live.bilibili.com/88001')
        with patch.object(bilibili_mod.wbi, 'sign'), \
                patch.object(bilibili_mod.wbi, 'key', 'test_wbi_key'), \
                patch.object(bilibili_mod.client, 'get', new=AsyncMock(return_value=_make_bili_room_resp(room_id=88001))), \
                patch.object(bili_next, 'update_wbi', new=AsyncMock()), \
                patch.object(bili_next, 'check_login_status', new=AsyncMock(return_value=1)), \
                patch.object(bili_next, 'aget_stream', new=AsyncMock(return_value=stream_ok)):
            ok_next = asyncio.run(bili_next.acheck_stream(is_check=False))
        self.assertTrue(ok_next)
        self.assertEqual(bilibili_mod._BILIUP_PENALTY_STATE['88001']['level'], 0)

        # 场景 B：File too large (EFBIG) 且已写入 >= MIN_VALID_MEDIA_BYTES (2048B)
        # 验证：保留正常截断视频并入库、回滚历史 last_time、经 handler 穿透 delay 立即上传
        download_mod.clear_disk_full_cooldown()
        old_last_time = time.time() - 1200.0
        bilibili_mod._BILIUP_PENALTY_STATE['88002'] = {'level': 0, 'last_time': old_last_time}

        bili_efbig = bilibili_mod.Bililive('bili_efbig', 'https://live.bilibili.com/88002')
        bili_efbig.downloader = 'ffmpeg'
        bili_efbig.filename_prefix = 'efbig_valid'

        def fake_ffmpeg_efbig(cmd, **kwargs):
            part_path = cmd[-1]
            with open(part_path, 'wb') as f:
                f.write(b'V' * 2048)  # >= 1024B 有效截断视频
            proc = _FakeSubprocess(cmd, returncode=1)
            proc.stdout.push(b'Error writing frame: File too large\n')
            proc.stdout.push_eof()
            return proc

        with patch.object(bilibili_mod.wbi, 'sign'), \
                patch.object(bilibili_mod.wbi, 'key', 'test_wbi_key'), \
                patch.object(bilibili_mod.client, 'get', new=AsyncMock(return_value=_make_bili_room_resp(room_id=88002))), \
                patch.object(bili_efbig, 'update_wbi', new=AsyncMock()), \
                patch.object(bili_efbig, 'check_login_status', new=AsyncMock(return_value=1)), \
                patch.object(bili_efbig, 'aget_stream', new=AsyncMock(return_value=stream_ok)), \
                patch('biliup.engine.download.shutil.which', return_value='/usr/bin/ffmpeg'), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=fake_ffmpeg_efbig), \
                patch('biliup.common.notify.send_notification') as mock_notify_efbig:
            efbig_info = self._run_with_bg_loop(bili_efbig.start)

        for t in bili_efbig.segment_processor_thread:
            t.join(timeout=5)

        self.assertTrue(efbig_info['disk_soft_triggered'])
        self.assertFalse(os.path.exists('efbig_valid.flv.part'))
        self.assertTrue(os.path.isfile('efbig_valid.flv'))
        with self._TestSession() as db:
            self.assertEqual(db_mod.get_file_list(db, bili_efbig.database_row_id), ['efbig_valid.flv'])
        self.assertEqual(mock_notify_efbig.call_args.kwargs['error_type'], 'disk_full_write_error')
        self.assertEqual(bilibili_mod._BILIUP_PENALTY_STATE['88002']['level'], 0)
        self.assertEqual(bilibili_mod._BILIUP_PENALTY_STATE['88002']['last_time'], old_last_time)

        # 验证 handler.process_upload 收到 disk_soft_triggered=True 穿透 delay 立即上传清理
        config['delay'] = 300
        app_mod.context['PluginInfo'] = SimpleNamespace(url_status={bili_efbig.url: 0}, inverted_index={})
        mock_file = UploadBase.FileInfo(video='efbig_valid.flv', danmaku=None)
        with patch('biliup.handler.UploadBase.file_list', return_value=[mock_file]), \
                patch('biliup.handler.UploadBase.get_max_upload_count', return_value=0), \
                patch('biliup.handler.upload', return_value=[mock_file]) as mock_up, \
                patch('biliup.handler.uploaded') as mock_uploaded, \
                patch('biliup.handler._wait_upload_delay') as mock_delay:
            handler_mod.process_upload(Event(handler_mod.UPLOAD, (efbig_info,)))
        mock_delay.assert_not_called()
        mock_up.assert_called_once()
        mock_uploaded.assert_called_once()

    def test_mesio_disk_full_drops_zero_and_tiny_fragments_keeps_valid_and_no_ffmpeg_fallback(self):
        stream_ok = {
            10000: {'tx': {'url': {'host': 'https://tx.cdn', 'base_url': '/live.flv?', 'extra': 'cdn=tx'}}}
        }
        bili = bilibili_mod.Bililive('mesio_enospc', 'https://live.bilibili.com/88003')
        bili.downloader = 'mesio'
        bili.filename_prefix = 'mesio_disk'

        def fake_mesio_enospc(cmd, **kwargs):
            sdir = cmd[cmd.index('-o') + 1]
            # seg_000 达到阈值 (300B when MIN_VALID_MEDIA_BYTES=256), seg_001 为极小残片 (100B), seg_002 为 0B
            with open(os.path.join(sdir, 'seg_000.flv'), 'wb') as f:
                f.write(b'M' * 300)
            with open(os.path.join(sdir, 'seg_001.flv'), 'wb') as f:
                f.write(b'T' * 100)
            with open(os.path.join(sdir, 'seg_002.flv'), 'wb') as f:
                pass
            proc = _FakeSubprocess(cmd, returncode=2)  # 即便返回 exit code 2 也绝不能回退 ffmpeg
            proc.stdout.push(f'Closed segment path={os.path.join(sdir, "seg_000.flv")} index=0\n'.encode('utf-8'))
            proc.stdout.push(b'ERROR writing segment: No space left on device (os error 28)\n')
            proc.stdout.push_eof()
            return proc

        with patch('biliup.engine.download.MIN_VALID_MEDIA_BYTES', 256), \
                patch('biliup.engine.download._MESIO_POLL_INTERVAL', 0.02), \
                patch('biliup.engine.download._resolve_mesio_binary', return_value='/usr/bin/mesio'), \
                patch('biliup.engine.download.shutil.which', return_value='/usr/bin/ffmpeg'), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=fake_mesio_enospc), \
                patch.object(bili, 'ffmpeg_download') as mock_ffmpeg_fb, \
                patch.object(bilibili_mod.wbi, 'sign'), \
                patch.object(bilibili_mod.wbi, 'key', 'test_wbi_key'), \
                patch.object(bilibili_mod.client, 'get', new=AsyncMock(return_value=_make_bili_room_resp(room_id=88003))), \
                patch.object(bili, 'update_wbi', new=AsyncMock()), \
                patch.object(bili, 'check_login_status', new=AsyncMock(return_value=1)), \
                patch.object(bili, 'aget_stream', new=AsyncMock(return_value=stream_ok)) as mock_aget, \
                patch('biliup.common.notify.send_notification') as mock_notify:
            info = self._run_with_bg_loop(bili.start)

        for t in bili.segment_processor_thread:
            t.join(timeout=5)

        self.assertEqual(mock_aget.await_count, 1)
        mock_ffmpeg_fb.assert_not_called()
        self.assertTrue(info['disk_soft_triggered'])
        self.assertTrue(os.path.isfile('mesio_disk.flv'))
        self.assertFalse(os.path.exists('mesio_disk_p001.flv'))
        self.assertFalse(os.path.exists('.mesio_tmp'))
        with self._TestSession() as db:
            self.assertEqual(db_mod.get_file_list(db, bili.database_row_id), ['mesio_disk.flv'])
        self.assertEqual(mock_notify.call_args.kwargs['error_type'], 'disk_full_write_error')
        self.assertEqual(bilibili_mod._BILIUP_PENALTY_STATE['88003']['last_time'], 0)
        self.assertEqual(bilibili_mod._BILIUP_PENALTY_STATE['88003']['level'], 0)

        # 验证遇到 EFBIG/File too large 后，即便随后在 final=False 阶段收到该小残片的 Closed 日志也不会泄漏发布
        download_mod.clear_disk_full_cooldown()
        bili2 = bilibili_mod.Bililive('mesio_tiny_closed', 'https://live.bilibili.com/88004')
        bili2.downloader = 'mesio'
        bili2.filename_prefix = 'mesio_tiny'
        bili2.raw_stream_url = 'https://tx.cdn/live.flv'

        def fake_mesio_tiny_closed(cmd, **kwargs):
            sdir = cmd[cmd.index('-o') + 1]
            with open(os.path.join(sdir, 'seg_000.flv'), 'wb') as f:
                f.write(b'S' * 128)  # < 1024B
            proc = _FakeSubprocess(cmd, returncode=1)
            proc.stdout.push(b'File too large\n')
            proc.stdout.push(f'Closed segment path={os.path.join(sdir, "seg_000.flv")} index=0\n'.encode('utf-8'))
            proc.stdout.push_eof()
            return proc

        with patch('biliup.engine.download._MESIO_POLL_INTERVAL', 0.02), \
                patch('biliup.engine.download.SessionLocal', self._TestSession), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=fake_mesio_tiny_closed):
            ret2 = bili2.mesio_download('/usr/bin/mesio')
        self.assertFalse(ret2)
        self.assertTrue(bili2._disk_full_triggered)
        self.assertFalse(os.path.exists('mesio_tiny.flv'))

    # ------------------------------------------------------------------
    # 问题 #13：stream_read_timeout 参数化 + ffmpeg / mesio 黑洞流看门狗
    # ------------------------------------------------------------------
    def test_stream_read_timeout_parameterization_and_defaults(self):
        class _StubDL(download_mod.DownloadBase):
            async def acheck_stream(self, is_check=False):
                return True

        # 默认值兼容：ffmpeg=20s (20000000), mesio=30s
        dl_default = _StubDL('u', 'https://example.com/1', suffix='flv')
        dl_default.raw_stream_url = 'https://cdn.example/live.flv'
        dl_default.stream_stall_timeout = 0

        captured_ff = []
        captured_mesio = []

        def cap_ff(cmd, **kwargs):
            captured_ff.append(list(cmd))
            proc = _FakeSubprocess(cmd, returncode=0)
            proc.stdout.push_eof()
            return proc

        def cap_mesio(cmd, **kwargs):
            captured_mesio.append(list(cmd))
            proc = _FakeSubprocess(cmd, returncode=1)
            proc.stdout.push_eof()
            return proc

        with patch('biliup.engine.download.SessionLocal', self._TestSession), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=cap_ff):
            dl_default.ffmpeg_download()
        self.assertEqual(captured_ff[-1][captured_ff[-1].index('-rw_timeout') + 1], '20000000')

        with patch('biliup.engine.download.SessionLocal', self._TestSession), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=cap_mesio):
            dl_default.mesio_download('/usr/bin/mesio')
        m_cmd = captured_mesio[-1]
        self.assertEqual(m_cmd[m_cmd.index('--connect-timeout') + 1], '20')
        self.assertEqual(m_cmd[m_cmd.index('--read-timeout') + 1], '30')

        # 显式全局配置 + 单主播 override 覆盖
        config['stream_read_timeout'] = 45
        dl_custom = _StubDL('u2', 'https://example.com/2', suffix='flv')
        dl_custom.raw_stream_url = 'https://cdn.example/live.m3u8'
        dl_custom.stream_stall_timeout = 0
        dl_custom.stream_read_timeout = 12  # 模拟 override 注入

        captured_sl = []

        def cap_sl_ff(cmd, **kwargs):
            captured_sl.append(list(cmd))
            proc = _FakeSubprocess(cmd, returncode=0)
            proc.stdout.push_eof()
            return proc

        with patch('biliup.engine.download.SessionLocal', self._TestSession), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=cap_sl_ff):
            dl_custom.ffmpeg_download(use_streamlink=True)
        sl_cmd = captured_sl[0]
        self.assertEqual(sl_cmd[sl_cmd.index('--http-timeout') + 1], '12')
        self.assertEqual(sl_cmd[sl_cmd.index('--stream-timeout') + 1], '12')

        with patch('biliup.engine.download.SessionLocal', self._TestSession), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=cap_ff):
            dl_custom.ffmpeg_download(use_streamlink=False)
        self.assertEqual(captured_ff[-1][captured_ff[-1].index('-rw_timeout') + 1], '12000000')

        with patch('biliup.engine.download.SessionLocal', self._TestSession), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=cap_mesio):
            dl_custom.mesio_download('/usr/bin/mesio')
        m_cmd2 = captured_mesio[-1]
        self.assertEqual(m_cmd2[m_cmd2.index('--read-timeout') + 1], '12')

    def test_ffmpeg_and_streamlink_stall_watchdog_reconnect_and_disable(self):
        class _WatchdogDL(download_mod.DownloadBase):
            def __init__(self):
                super().__init__('wd_up', 'https://example.com/live', suffix='flv')
                self.downloader = 'streamlink'
                self.raw_stream_url = 'https://cdn.example/hung.m3u8'
                self.round = 0

            async def acheck_stream(self, is_check=False):
                self.round += 1
                self.raw_stream_url = f'https://cdn.example/round_{self.round}.m3u8'
                return True

        dl = _WatchdogDL()
        dl.filename_prefix = 'wd_seg'
        dl.stream_stall_timeout = 0.15

        attempts = {'count': 0, 'procs': []}

        def fake_popen(cmd, **kwargs):
            attempts['count'] += 1
            if cmd[0] == 'streamlink':
                sl_proc = _FakeSubprocess(cmd, returncode=0)
                attempts['procs'].append(('streamlink', sl_proc))
                return sl_proc
            # ffmpeg 进程：第 1 次拉流写 2048B 后假死不动；第 2 次正常写完退出
            part_path = cmd[-1]
            if attempts['count'] <= 2:
                with open(part_path, 'wb') as f:
                    f.write(b'G' * 2048)
                # 即使 terminate 返回 0，看门狗仍须令 ffmpeg_download 返回 False 触发重连
                ff_proc = _FakeSubprocess(cmd, returncode=0)
                attempts['procs'].append(('ffmpeg_stall', ff_proc))
                return ff_proc
            else:
                with open(part_path, 'wb') as f:
                    f.write(b'K' * 2048)
                ff_proc = _FakeSubprocess(cmd, returncode=0)
                ff_proc.stdout.push_eof()
                attempts['procs'].append(('ffmpeg_ok', ff_proc))
                return ff_proc

        # 第 1 轮 run() 因黑洞流停滞返回 False 并置 _retryable_failure=True；第 2 轮重连成功
        with patch('biliup.engine.download.shutil.which', return_value='/usr/bin/ffmpeg'), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=fake_popen):
            with self.assertLogs('biliup', level='WARNING') as wd_logs:
                ok1 = self._run_with_bg_loop(dl.run)
            self.assertFalse(ok1)
            self.assertTrue(dl._retryable_failure)
            self.assertIsNone(dl.raw_stream_url)
            self.assertTrue(os.path.isfile('wd_seg.flv'))
            self.assertTrue(any('假死' in msg or '黑洞' in msg for msg in wd_logs.output))

            ok2 = self._run_with_bg_loop(dl.run)
            self.assertTrue(ok2)

        # 看门狗被触发时 streamlink_proc 和 ffmpeg proc 均被终止
        self.assertTrue(attempts['procs'][0][1].terminated)
        self.assertTrue(attempts['procs'][1][1].terminated)

        # 确认 stream_stall_timeout <= 0 关闭看门狗（即使短暂未创建文件也不启动看门狗）
        dl_off = _WatchdogDL()
        dl_off.stream_stall_timeout = 0
        dl_off.filename_prefix = 'wd_off'

        def fake_popen_fast(cmd, **kwargs):
            p = _FakeSubprocess(cmd, returncode=0)
            if cmd[0] != 'streamlink':
                p.stdout.push_eof()
            return p

        with patch('biliup.engine.download.subprocess.Popen', side_effect=fake_popen_fast):
            self.assertTrue(dl_off.ffmpeg_download(use_streamlink=True))

        # 验证 terminate 挂起时看门狗会 wait(timeout=5) -> kill() 兜底
        dl_kill = _WatchdogDL()
        dl_kill.stream_stall_timeout = 0.08
        dl_kill.filename_prefix = 'wd_kill'
        hung_holder = {}

        def fake_popen_hung(cmd, **kwargs):
            def hung_terminate(p):
                p.terminated = True
                # 忽略 terminate，继续阻塞直到 kill()

            def hung_wait(timeout=None):
                if hung_holder.get('killed') or timeout is None or timeout < 3:
                    p.returncode = -9
                    return -9
                raise subprocess.TimeoutExpired(cmd, timeout)

            p = _FakeSubprocess(cmd, returncode=-9, on_terminate=hung_terminate)
            p.wait = hung_wait
            def on_kill_hook(proc):
                hung_holder['killed'] = True
                proc.returncode = -9
                proc.stdout.push_eof()
            p._on_kill = on_kill_hook
            hung_holder['proc'] = p
            return p

        with patch('biliup.engine.download.subprocess.Popen', side_effect=fake_popen_hung):
            ret_kill = dl_kill.ffmpeg_download(use_streamlink=False)
        self.assertFalse(ret_kill)
        self.assertTrue(hung_holder['proc'].terminated)
        self.assertTrue(hung_holder['proc'].killed)

    def test_mesio_stall_watchdog_triggers_on_freeze_and_ignores_segment_rotation(self):
        class _MesioWD(download_mod.DownloadBase):
            async def acheck_stream(self, is_check=False):
                return True

        # 1. 正常切分段（seg_000 移出导致 session_tmp_dir 总字节下降，但 segments_moved 增加）不得误触发！
        dl_ok = _MesioWD('mesio_rot', 'https://live.bilibili.com/9001', suffix='flv')
        dl_ok.downloader = 'mesio'
        dl_ok.raw_stream_url = 'https://tx.cdn/live.flv'
        dl_ok.filename_prefix = 'rot_ok'
        dl_ok.stream_stall_timeout = 10.0

        rot_clock = {'now': 100.0}
        rot_state = {'step': 0}

        def fake_mesio_rotation(cmd, **kwargs):
            sdir = cmd[cmd.index('-o') + 1]
            seg0 = os.path.join(sdir, 'seg_000.flv')
            seg1 = os.path.join(sdir, 'seg_001.flv')
            with open(seg0, 'wb') as f:
                f.write(b'R' * 4096)

            def on_poll(p):
                rot_state['step'] += 1
                step = rot_state['step']
                if step == 1:
                    # 推送 Closed segment 并在 8 秒时移出 seg_000（目录字节从 4096 -> 0）
                    rot_clock['now'] = 108.0
                    p.stdout.push(f'Closed segment path={seg0} index=0\n'.encode('utf-8'))
                elif step == 3:
                    # t=115 (> 10s since start=100!): seg_001 写入 500B，因为 t=108 已因 segments_moved 刷新，不该超时！
                    self.assertEqual(p.signals, [])
                    self.assertFalse(p.killed)
                    rot_clock['now'] = 115.0
                    with open(seg1, 'wb') as f:
                        f.write(b'S' * 1500)
                elif step == 4:
                    # t=122 (> 10s since t=108!): 因 t=115 字节增长刷新过，仍不该超时！
                    self.assertEqual(p.signals, [])
                    self.assertFalse(p.killed)
                    rot_clock['now'] = 122.0
                    p.stdout.push_eof()
                    return 0
                return None

            return _FakeSubprocess(cmd, returncode=0, on_poll=on_poll)

        with patch('biliup.engine.download._MESIO_POLL_INTERVAL', 0.01), \
                patch('biliup.engine.download.SessionLocal', self._TestSession), \
                patch('biliup.engine.download.time.monotonic', side_effect=lambda: rot_clock['now']), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=fake_mesio_rotation):
            ret_rot = dl_ok.mesio_download('/usr/bin/mesio')

        for t in dl_ok.segment_processor_thread:
            t.join(timeout=5)
        self.assertTrue(ret_rot)
        self.assertTrue(os.path.isfile('rot_ok.flv'))
        self.assertTrue(os.path.isfile('rot_ok_p001.flv'))

        # 2. 黑洞流停滞超阈值：发优雅停机信号，且 run() 标记 _retryable_failure=True
        dl_stall = _MesioWD('mesio_stall', 'https://live.bilibili.com/9002', suffix='flv')
        dl_stall.downloader = 'mesio'
        dl_stall.raw_stream_url = 'https://tx.cdn/live.flv'
        dl_stall.filename_prefix = 'mesio_stalled'
        dl_stall.stream_stall_timeout = 10.0

        stall_clock = {'now': 200.0}
        stall_holder = {}

        def fake_mesio_stall(cmd, **kwargs):
            sdir = cmd[cmd.index('-o') + 1]
            with open(os.path.join(sdir, 'seg_000.flv'), 'wb') as f:
                f.write(b'Z' * 1500)

            def on_poll(p):
                if not stall_holder.get('bumped'):
                    stall_holder['bumped'] = True
                    return None
                # 时钟推进超过 10s 阈值且无任何增长或新移出
                stall_clock['now'] = 212.0
                return None

            def on_sig(p, sig):
                stall_holder['sig'] = sig
                p.returncode = 0
                p.stdout.push_eof()

            proc = _FakeSubprocess(cmd, returncode=0, on_poll=on_poll, on_signal=on_sig)
            stall_holder['proc'] = proc
            return proc

        with patch('biliup.engine.download._MESIO_POLL_INTERVAL', 0.01), \
                patch('biliup.engine.download._resolve_mesio_binary', return_value='/usr/bin/mesio'), \
                patch('biliup.engine.download.time.monotonic', side_effect=lambda: stall_clock['now']), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=fake_mesio_stall):
            with self.assertLogs('biliup', level='WARNING') as mesio_logs:
                ok_run = self._run_with_bg_loop(dl_stall.run)

        self.assertFalse(ok_run)
        self.assertTrue(dl_stall._retryable_failure)
        self.assertIsNone(dl_stall.raw_stream_url)
        self.assertIn('sig', stall_holder)
        self.assertTrue(any('假死' in msg or '黑洞' in msg for msg in mesio_logs.output))

    # ------------------------------------------------------------------
    # 问题 #14：控制字符清理 + UTF-8 安全字节截断（保留时间戳、杜绝 Errno 36）
    # ------------------------------------------------------------------
    def test_get_valid_filename_and_utf8_truncation_safety(self):
        cleaned = download_mod.get_valid_filename('\n\r\t 主播\r\n测试\t标题\x00\x1f\u2028...\n ')
        self.assertEqual(cleaned, '主播 测试 标题')
        for bad in ('\r', '\n', '\t', '\x00', '\u2028', '\u2029'):
            self.assertNotIn(bad, cleaned)

        with self.assertRaises(RuntimeError):
            download_mod.get_valid_filename('\r\n\t ...  ')

        # 多字节 UTF-8 安全截断：绝不截出半个字符，不产生孤立 %
        text_cn = '测试中文标题' * 30  # 540 bytes
        cut_cn = download_mod._truncate_utf8_bytes(text_cn, 200)
        self.assertLessEqual(len(cut_cn.encode('utf-8')), 200)
        cut_cn.encode('utf-8').decode('utf-8')  # 合法 UTF-8

        pct_cut = download_mod._truncate_utf8_bytes('abc100%%', 7, preserve_percent_pairs=True)
        self.assertEqual(pct_cut, 'abc100')
        pct_even = download_mod._truncate_utf8_bytes('abc100%%end', 8, preserve_percent_pairs=True)
        self.assertEqual(pct_even, 'abc100%%')

    def test_gen_download_filename_and_mesio_and_cover_stay_under_255_bytes_and_preserve_timestamp(self):
        class _NameDL(download_mod.DownloadBase):
            async def acheck_stream(self, is_check=False):
                return True

        dirty_title = '【超长\r\n\t直播\x00标题\u2028】' + ('今天也要打电动啊测试汉字' * 25)
        for prefix in (
            '{streamer}%Y-%m-%d %H_%M_%S{title}',
            '{streamer}_{title}_%Y-%m-%d %H_%M_%S',
        ):
            with self.subTest(prefix=prefix):
                dl = _NameDL('测试主播', 'https://live.bilibili.com/1', suffix='flv')
                dl.room_title = dirty_title
                dl.filename_prefix = prefix

                fmt_name = dl.gen_download_filename(is_fmt=True)
                self.assertFalse(any(c in fmt_name for c in ('\r', '\n', '\t', '\x00', '\u2028', '\u2029')))
                self.assertLessEqual(len(fmt_name.encode('utf-8')), 200)
                self.assertLessEqual(len(f'{fmt_name}.flv.part'.encode('utf-8')), 255)
                self.assertIsNotNone(handler_mod._parse_filename_struct_time(f'{fmt_name}.flv'))

                # 实际在临时目录创建主文件及 .flv.part 与同秒 _p001 碰撞文件，验证不报 Errno 36
                part_path = f'{fmt_name}.flv.part'
                with open(part_path, 'wb') as f:
                    f.write(b'ok')
                self.assertTrue(os.path.isfile(part_path))

                # 验证连续创建占满 60 秒后仍回退到 _p001 且 <= 255B
                base_fmt = fmt_name
                dup = f'{base_fmt}_p001.flv.part'
                self.assertLessEqual(len(dup.encode('utf-8')), 255)
                with open(dup, 'wb') as f:
                    f.write(b'dup')
                self.assertTrue(os.path.isfile(dup))

                # is_fmt=False 模板同样不包含控制字符、不留悬空 %、展开后安全不超限
                raw_tmpl = dl.gen_download_filename(is_fmt=False)
                self.assertFalse(any(c in raw_tmpl for c in ('\r', '\n', '\t', '\x00', '\u2028', '\u2029')))
                expanded = time.strftime(raw_tmpl.encode('unicode-escape').decode(), time.localtime()).encode().decode('unicode-escape')
                self.assertLessEqual(len(f'{expanded}_p001.flv.part'.encode('utf-8')), 255)

        # 超长主播名无 {title}（默认模板）：保留尾部 %Y-%m-%dT%H_%M_%S 时间戳并控制前缀字节
        dl_long_streamer = _NameDL('超长主播名称测试' * 20, 'https://live.bilibili.com/2', suffix='flv')
        dl_long_streamer.filename_prefix = None
        fmt_long_s = dl_long_streamer.gen_download_filename(is_fmt=True)
        self.assertLessEqual(len(f'{fmt_long_s}_p001.flv.part'.encode('utf-8')), 255)
        self.assertIsNotNone(handler_mod._parse_filename_struct_time(f'{fmt_long_s}.flv'))
        tmpl_long_s = dl_long_streamer.gen_download_filename(is_fmt=False)
        self.assertIn('%Y-%m-%dT%H_%M_%S', tmpl_long_s)

        # 验证 _format_media_target 对异常长 base_name 仍限制在 255B 以内
        huge_base = ('超长分段名称' * 30) + '2026-12-11T14_00_00'
        target = download_mod._format_media_target(huge_base, '.flv', '.', 1)
        self.assertLessEqual(len(target.encode('utf-8')), 255)
        self.assertTrue(target.endswith('_p001.flv'))
        self.assertIn('2026-12-11T14_00_00', target)

        # 验证 download_cover 清理控制字符与截断超长文件名且实际写盘成功
        dl_cover = _NameDL('封面\n主播' + ('字' * 100), 'https://live.bilibili.com/3', suffix='flv')
        dl_cover.use_live_cover = True
        dl_cover.live_cover_url = 'https://img.example/pic.jpg'
        fake_resp = MagicMock(content=b'JPEGDATA')
        with patch('biliup.engine.download.requests.get', return_value=fake_resp):
            dl_cover.download_cover('封面\r\n' + ('超长内容' * 60) + '2026-12-11 14_00_00')
        self.assertIsNotNone(dl_cover.live_cover_path)
        self.assertTrue(os.path.isfile(dl_cover.live_cover_path))
        self.assertLessEqual(len(os.path.basename(dl_cover.live_cover_path).encode('utf-8')), 255)
        self.assertFalse(any(c in dl_cover.live_cover_path for c in ('\r', '\n', '\t')))
        self.assertIn('2026-12-11 14_00_00', os.path.basename(dl_cover.live_cover_path))

        # 验证 gen_download_filename(is_fmt=True) 触发同秒 _p001 去重分支及 mesio_download 真实发布超长脏标题文件
        dl_coll = _NameDL('碰撞主播', 'https://live.bilibili.com/4', suffix='flv')
        dl_coll.room_title = dirty_title
        dl_coll.filename_prefix = '{streamer}_{title}_%Y-%m-%d %H_%M_%S'
        fixed_ts = time.mktime((2026, 12, 11, 14, 0, 0, 0, 0, -1))
        with patch('biliup.engine.download.time.time', return_value=fixed_ts):
            first_fmt = dl_coll.gen_download_filename(is_fmt=True)
            with open(f'{first_fmt}.flv', 'wb') as f:
                f.write(b'first')
            # 占满 60 秒后应回退 _p001，且保留尾部时间戳并仍 <= 255B
            with patch('biliup.engine.download.os.path.exists', side_effect=lambda p: '_p001.' not in p):
                p001_fmt = dl_coll.gen_download_filename(is_fmt=True)
        self.assertTrue(p001_fmt.endswith('_p001'))
        self.assertEqual(p001_fmt[:p001_fmt.rfind('_p001')][:-2], first_fmt[:-2])
        self.assertLessEqual(len(f'{p001_fmt}.flv.part'.encode('utf-8')), 255)
        self.assertIsNotNone(handler_mod._parse_filename_struct_time(f'{p001_fmt}.flv'))

        dl_mesio_name = _NameDL('长名\n主播', 'https://live.bilibili.com/5', suffix='flv')
        dl_mesio_name.downloader = 'mesio'
        dl_mesio_name.room_title = dirty_title
        dl_mesio_name.filename_prefix = '{streamer}_{title}_%Y-%m-%d %H_%M_%S'

        def fake_mesio_dirty_title(cmd, **kwargs):
            sdir = cmd[cmd.index('-o') + 1]
            with open(os.path.join(sdir, 'seg_000.flv'), 'wb') as f:
                f.write(b'M' * 2048)
            p = _FakeSubprocess(cmd, returncode=0)
            p.stdout.push(f'Closed segment path={os.path.join(sdir, "seg_000.flv")} index=0\n'.encode('utf-8'))
            p.stdout.push_eof()
            return p

        with patch('biliup.engine.download._MESIO_POLL_INTERVAL', 0.01), \
                patch('biliup.engine.download.SessionLocal', self._TestSession), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=fake_mesio_dirty_title):
            self.assertTrue(dl_mesio_name.mesio_download('/usr/bin/mesio'))
        for t in dl_mesio_name.segment_processor_thread:
            t.join(timeout=5)
        flv_outputs = [f for f in os.listdir('.') if f.startswith('长名 主播') and f.endswith('.flv')]
        self.assertEqual(len(flv_outputs), 1)
        self.assertLessEqual(len(flv_outputs[0].encode('utf-8')), 255)
        self.assertIsNotNone(handler_mod._parse_filename_struct_time(flv_outputs[0]))

    def test_external_stop_rolls_back_bilibili_penalty_and_override_applies_timeouts(self):
        stream_ok = {
            10000: {'tx': {'url': {'host': 'https://tx.cdn', 'base_url': '/live.flv?', 'extra': 'cdn=tx'}}}
        }
        bili_stop = bilibili_mod.Bililive('bili_ext_stop', 'https://live.bilibili.com/88005')
        with patch.object(bilibili_mod.wbi, 'sign'), \
                patch.object(bilibili_mod.wbi, 'key', 'test_wbi_key'), \
                patch.object(bilibili_mod.client, 'get', new=AsyncMock(return_value=_make_bili_room_resp(room_id=88005))), \
                patch.object(bili_stop, 'update_wbi', new=AsyncMock()), \
                patch.object(bili_stop, 'check_login_status', new=AsyncMock(return_value=1)), \
                patch.object(bili_stop, 'aget_stream', new=AsyncMock(return_value=stream_ok)), \
                patch.object(bili_stop, 'download', side_effect=lambda: (bili_stop.request_stop(timeout=0.5), False)[1]):
            info_stop = self._run_with_bg_loop(bili_stop.start)

        self.assertFalse(info_stop['disk_soft_triggered'])
        self.assertEqual(bilibili_mod._BILIUP_PENALTY_STATE['88005']['last_time'], 0)
        self.assertEqual(bilibili_mod._BILIUP_PENALTY_STATE['88005']['level'], 0)

        # 验证 generic 插件可通过 override 注入 stream_stall_timeout / stream_read_timeout，且 Web diff 识别变更
        captured_dl = {}

        class FakeGenericDL(download_mod.DownloadBase):
            async def acheck_stream(self, is_check=False):
                return True

            def start(self):
                captured_dl['read'] = self._get_stream_read_timeout(20)
                captured_dl['stall'] = self._get_stream_stall_timeout()
                return {}

        with patch.object(downloader_mod.Plugin, 'download_plugins', []), \
                patch.object(downloader_mod.general, '__plugin__', FakeGenericDL):
            downloader_mod.download(
                'gen_up',
                'https://unknown.example/live/99',
                override={'stream_read_timeout': 15, 'stream_stall_timeout': 0},
            )
        self.assertEqual(captured_dl, {'read': 15, 'stall': 0.0})

        old_snap = {
            'url': 'https://live.bilibili.com/1',
            'format': 'flv',
            'opt_args': None,
            'time_range': None,
            'override': {'downloader': 'mesio'},
        }
        new_diff = {**old_snap, 'override': {'downloader': 'mesio', 'stream_stall_timeout': 30}}
        new_cookie = {**old_snap, 'override': {'downloader': 'mesio', 'bili_cookie_file': 'b.json'}}
        new_same = {**old_snap, 'remark': 'new_remark', 'override': {'downloader': 'mesio'}}
        self.assertTrue(web_mod._should_stop_active_download_on_update(old_snap, new_diff))
        self.assertTrue(web_mod._should_stop_active_download_on_update(old_snap, new_cookie))
        self.assertFalse(web_mod._should_stop_active_download_on_update(old_snap, new_same))

    def test_pr_review_reliability_fixes(self):
        import errno
        import io
        import queue
        import sqlite3
        from biliup.engine.sync_downloader import SyncDownloader
        import biliup.plugins.bili_webup_sync as sync_up_mod

        # 1. SQLite SQLITE_FULL + SQLAlchemy .orig wrapper + keyword detection
        class _FakeSQLiteErr(Exception):
            sqlite_errorcode = getattr(sqlite3, 'SQLITE_FULL', 13)

        class _FakeSAWrapper(Exception):
            def __init__(self, orig):
                super().__init__('wrapper')
                self.orig = orig

        self.assertTrue(download_mod._is_disk_full_error(_FakeSAWrapper(_FakeSQLiteErr('full'))))
        self.assertTrue(download_mod._is_disk_full_error('OperationalError: database or disk is full'))

        # 2. Bililive CAS rollback does NOT clobber newer session timestamp
        bili_cas = bilibili_mod.Bililive('cas_up', 'https://live.bilibili.com/99001')
        bilibili_mod._BILIUP_PENALTY_STATE['99001'] = {'level': 0, 'last_time': 1000.0}
        bili_cas._penalty_rollback_info = ('99001', 0, 500.0)
        bili_cas.on_non_upstream_abort()
        self.assertEqual(bilibili_mod._BILIUP_PENALTY_STATE['99001']['last_time'], 1000.0)

        bili_cas._penalty_rollback_info = ('99001', 123.0, 1000.0)
        bili_cas.on_non_upstream_abort()
        self.assertEqual(bilibili_mod._BILIUP_PENALTY_STATE['99001']['last_time'], 123.0)

        # 3. End-segment danmaku preserved: _begin_stop does NOT call dm.stop(), save runs before stop
        events = []

        class _DanmakuOrderDL(download_mod.DownloadBase):
            async def acheck_stream(self, is_check=False):
                return True

            def danmaku_init(self):
                dm = MagicMock()
                dm.start.side_effect = lambda: events.append('dm.start')
                dm.save.side_effect = lambda path: events.append('dm.save')
                dm.stop.side_effect = lambda: events.append('dm.stop')
                self.danmaku = dm

            def download(self):
                self._begin_stop()
                events.append('after_begin_stop')
                self.danmaku.save('seg.xml')
                return False

        dl_dm = _DanmakuOrderDL('dm_up', 'https://example.test/dm', suffix='flv')
        self._run_with_bg_loop(dl_dm.run)
        self.assertEqual(events, ['dm.start', 'after_begin_stop', 'dm.save', 'dm.stop'])

        # 4. Late-registered process escalates to kill() if graceful stop times out
        late_proc = MagicMock()
        late_proc.poll.return_value = None
        late_proc.wait.side_effect = [subprocess.TimeoutExpired(cmd='ffmpeg', timeout=2.0), -9]
        dl_late = _DanmakuOrderDL('late_up', 'https://example.test/late', suffix='flv')
        dl_late._stop_event.set()
        dl_late._register_proc(late_proc)
        late_proc.terminate.assert_called_once()
        late_proc.kill.assert_called_once()

        # 5. _explicit_overrides preserves explicit override equal to initial global; inf/nan fallback
        config.data['stream_read_timeout'] = 30
        config.data['stream_stall_timeout'] = 45
        dl_ov = _DanmakuOrderDL('ov_up', 'https://example.test/ov', suffix='flv')
        dl_ov._explicit_overrides = {'stream_read_timeout'}
        config.data['stream_read_timeout'] = None
        config.data['stream_stall_timeout'] = None
        self.assertEqual(dl_ov._get_stream_read_timeout(20), 30)
        self.assertEqual(dl_ov._get_stream_stall_timeout(), 60.0)

        dl_ov.stream_read_timeout = float('inf')
        dl_ov.stream_stall_timeout = float('nan')
        self.assertEqual(dl_ov._get_stream_read_timeout(20), 20)
        self.assertEqual(dl_ov._get_stream_stall_timeout(), 60.0)

        # 6. ffmpeg_segment_download captures ENOSPC from stderr
        class _SegErrProc:
            def __init__(self, args, **kwargs):
                self.args = args
                self.stdout = io.BytesIO(b'')
                self.stderr = io.BytesIO(b'av_interleaved_write_frame(): No space left on device\n')
                self.returncode = 1

            def poll(self):
                return self.returncode

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return self.returncode

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        dl_seg = _DanmakuOrderDL('seg_up', 'https://example.test/seg', suffix='flv')
        dl_seg.raw_stream_url = 'https://cdn.example/live.flv'
        with patch('biliup.engine.download.subprocess.Popen', side_effect=lambda a, **kw: _SegErrProc(a, **kw)):
            ok_seg = dl_seg.ffmpeg_segment_download()
        self.assertFalse(ok_seg)
        self.assertTrue(dl_seg._disk_full_triggered)

        # 7. _finalize_ffmpeg_segment propagates rename ENOSPC -> ffmpeg_download returns False
        class _ZeroExitProc:
            def __init__(self, args, **kwargs):
                with open(args[-1], 'wb') as f:
                    f.write(b'X' * 2048)
                self.stdout = io.BytesIO(b'')
                self.returncode = 0

            def poll(self):
                return 0

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        dl_ren = _DanmakuOrderDL('ren_up', 'https://example.test/ren', suffix='flv')
        dl_ren.raw_stream_url = 'https://cdn.example/live.flv'
        with patch('biliup.engine.download.subprocess.Popen', side_effect=lambda a, **kw: _ZeroExitProc(a, **kw)), \
                patch('biliup.engine.download._rename_with_retry', side_effect=OSError(errno.ENOSPC, 'No space left on device')):
            ok_ren = dl_ren.ffmpeg_download()
        self.assertFalse(ok_ren)
        self.assertTrue(dl_ren._disk_full_triggered)

        # 8. SyncDownloader.run() returns False on abort & sets stop_event + puts None in finally
        vq = queue.SimpleQueue()
        abort_ev = threading.Event()
        abort_ev.set()
        sd = SyncDownloader(stream_url='https://cdn.example/live.flv', video_queue=vq, abort_event=abort_ev)
        self.assertFalse(sd.run())
        self.assertTrue(sd.stop_event.is_set())
        self.assertIsNone(vq.get_nowait())

        # BiliWebAsync.upload exits cleanly when stop_event is already set without spawning extra threads
        up_q = queue.SimpleQueue()
        up_stop = threading.Event()
        up_stop.set()
        fake_bili = MagicMock()
        with patch.object(sync_up_mod, 'BiliBili', return_value=fake_bili):
            u = sync_up_mod.BiliWebAsync(
                principal='',
                data={'title': 't', 'format_title': 't', 'name': 'n', 'url': 'https://cdn.example/live.flv'},
                video_queue=up_q,
                submit_api='client',
                lines='AUTO',
            )
            u.upload(total_size=1024, stop_event=up_stop, output_prefix='p')
        fake_bili.upload_stream.assert_not_called()

        # BiliWebAsync.upload on queue.Empty WITHOUT abort_event when data_size == 0
        # forwards None without setting cancel_event, and exits via data_size < 100
        class _EmptyQueue:
            def get(self, timeout=None):
                raise queue.Empty()

        up_stop2 = threading.Event()
        captured_upload = {}

        def _fake_upload_stream(vq_arg, *_args, cancel_event=None, **_kwargs):
            captured_upload['sentinel'] = vq_arg.get(timeout=2)
            captured_upload['cancelled'] = bool(cancel_event and cancel_event.is_set())

        fake_bili2 = MagicMock()
        fake_bili2.upload_stream.side_effect = _fake_upload_stream
        with patch.object(sync_up_mod, 'BiliBili', return_value=fake_bili2):
            u2 = sync_up_mod.BiliWebAsync(
                principal='',
                data={'title': 't', 'format_title': 't', 'name': 'n', 'url': 'https://cdn.example/live.flv'},
                video_queue=_EmptyQueue(),
                submit_api='client',
                lines='AUTO',
            )
            u2.upload(total_size=1024, stop_event=up_stop2, output_prefix='p')
        fake_bili2.upload_stream.assert_called_once()
        self.assertIsNone(captured_upload['sentinel'])
        self.assertFalse(captured_upload['cancelled'])
        self.assertTrue(up_stop2.is_set())

    def test_ffmpeg_segment_download_keeps_final_segment_on_stop_and_drops_tiny_disk_full_fragment(self):
        import io

        class _DummySegDL(download_mod.DownloadBase):
            async def acheck_stream(self, is_check=False):
                return True

        # 1. _stop_event 触发后，FFmpeg 刷出的最后一个分段仍会被重命名并触发回调
        dl = _DummySegDL('seg_final', 'https://example.test/seg_final', suffix='flv')
        dl.raw_stream_url = 'https://cdn.example/live.flv'
        final_seg_path = os.path.join(self._tmpdir.name, 'raw_final_0.flv')
        with open(final_seg_path, 'wb') as f:
            f.write(b'A' * 2048)

        class _StopFinalSegProc:
            def __init__(self, args, **kwargs):
                self.args = args
                self._lines = [f'{final_seg_path}\n'.encode('utf-8'), b'']
                self.stdout = self
                self.stderr = io.BytesIO(b'')
                self.returncode = 0

            def readline(self):
                if len(self._lines) == 2:
                    # 模拟停机信号在 FFmpeg 刷出末段行时已置位
                    dl._stop_event.set()
                return self._lines.pop(0) if self._lines else b''

            def poll(self):
                return self.returncode

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return self.returncode

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        renamed = []
        callbacks = []
        dl._DownloadBase__download_segment_callback = lambda fn: callbacks.append(fn)

        with patch('biliup.engine.download._rename_with_retry', side_effect=lambda old, new: renamed.append((old, new))), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=lambda a, **kw: _StopFinalSegProc(a, **kw)):
            ok = dl.ffmpeg_segment_download()

        self.assertFalse(ok)
        self.assertEqual(len(renamed), 1)
        self.assertEqual(renamed[0][0], final_seg_path)
        self.assertEqual(len(callbacks), 1)

        # 2. _disk_full_triggered 时，小于 MIN_VALID_MEDIA_BYTES 的残片直接删除不重命名
        dl_tiny = _DummySegDL('seg_tiny', 'https://example.test/seg_tiny', suffix='flv')
        dl_tiny.raw_stream_url = 'https://cdn.example/live.flv'
        tiny_seg_path = os.path.join(self._tmpdir.name, 'raw_tiny_0.flv')
        with open(tiny_seg_path, 'wb') as f:
            f.write(b'X' * 16)

        class _DiskFullTinySegProc:
            def __init__(self, args, **kwargs):
                self._lines = [f'{tiny_seg_path}\n'.encode('utf-8'), b'']
                self.stdout = self
                self.stderr = io.BytesIO(b'')
                self.returncode = 1

            def readline(self):
                if len(self._lines) == 2:
                    dl_tiny._disk_full_triggered = True
                return self._lines.pop(0) if self._lines else b''

            def poll(self):
                return self.returncode

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return self.returncode

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        tiny_renamed = []
        tiny_callbacks = []
        dl_tiny._DownloadBase__download_segment_callback = lambda fn: tiny_callbacks.append(fn)

        with patch('biliup.engine.download._rename_with_retry', side_effect=lambda old, new: tiny_renamed.append((old, new))), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=lambda a, **kw: _DiskFullTinySegProc(a, **kw)):
            ok_tiny = dl_tiny.ffmpeg_segment_download()

        self.assertFalse(ok_tiny)
        self.assertEqual(tiny_renamed, [])
        self.assertEqual(tiny_callbacks, [])
        self.assertFalse(os.path.exists(tiny_seg_path))

        # 3. rename 遇 ENOSPC 时标记 _disk_full_triggered、停止进程且不回调不存在的目标
        dl_enospc = _DummySegDL('seg_enospc', 'https://example.test/seg_enospc', suffix='flv')
        dl_enospc.raw_stream_url = 'https://cdn.example/live.flv'
        enospc_seg_path = os.path.join(self._tmpdir.name, 'raw_enospc_0.flv')
        with open(enospc_seg_path, 'wb') as f:
            f.write(b'B' * 2048)

        enospc_callbacks = []
        dl_enospc._DownloadBase__download_segment_callback = lambda fn: enospc_callbacks.append(fn)

        class _EnospcRenameProc:
            def __init__(self, args, **kwargs):
                self._lines = [f'{enospc_seg_path}\n'.encode('utf-8'), b'']
                self.stdout = self
                self.stderr = io.BytesIO(b'')
                self.returncode = 0
                self.stopped = False

            def readline(self):
                return self._lines.pop(0) if self._lines else b''

            def poll(self):
                return None if not self.stopped else 0

            def terminate(self):
                self.stopped = True

            def wait(self, timeout=None):
                self.stopped = True
                return 0

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        with patch('biliup.engine.download._rename_with_retry', side_effect=OSError(errno.ENOSPC, 'No space left on device')), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=lambda a, **kw: _EnospcRenameProc(a, **kw)):
            ok_enospc = dl_enospc.ffmpeg_segment_download()

        self.assertFalse(ok_enospc)
        self.assertTrue(dl_enospc._disk_full_triggered)
        self.assertEqual(enospc_callbacks, [])

    def test_bili_webup_sync_distinguishes_normal_stop_queue_empty_and_explicit_abort(self):
        import biliup.plugins.bili_webup_sync as sync_up_mod

        # Case 1: 正常结束（stop_event 在尾部数据读完前已置位，但 abort_event 未置位）
        # 末段必须完整消费、不被 cancel_event 取消，且 queue_reader_generator 正常补零产出全部块
        stop_ev_1 = threading.Event()
        abort_ev_1 = threading.Event()
        consumed_chunks_1 = []
        cancelled_1 = []

        class _TrailingStopQueue:
            def __init__(self):
                self._items = [b'A' * 64, b'B' * 64, None]

            def get(self, timeout=None):
                item = self._items.pop(0)
                if len(self._items) == 2:
                    # 模拟 SyncDownloader 在放入尾部后于 finally 设置 stop_event
                    stop_ev_1.set()
                return item

        real_bili_cls = sync_up_mod.BiliBili

        def _fake_upload_stream_1(vq_arg, *_args, cancel_event=None, **_kwargs):
            bili_helper = real_bili_cls(sync_up_mod.Data())
            bili_helper.save_dir = None
            chunks = list(bili_helper.queue_reader_generator(vq_arg, chunk_size=64, max_size=256, cancel_event=cancel_event))
            consumed_chunks_1.extend(chunks)
            cancelled_1.append(bool(cancel_event and cancel_event.is_set()))

        fake_bili_1 = MagicMock()
        fake_bili_1.upload_stream.side_effect = _fake_upload_stream_1
        with patch.object(sync_up_mod, 'BiliBili', return_value=fake_bili_1):
            u1 = sync_up_mod.BiliWebAsync(
                principal='',
                data={'title': 't', 'format_title': 't', 'name': 'n', 'url': 'https://cdn.example/live.flv'},
                video_queue=_TrailingStopQueue(),
                submit_api='client',
                lines='AUTO',
            )
            u1.upload(total_size=256, stop_event=stop_ev_1, output_prefix='seg1', abort_event=abort_ev_1)

        fake_bili_1.upload_stream.assert_called_once()
        self.assertEqual(cancelled_1, [False])
        # 2 个真实数据块 + 2 个 0x00 补齐块 + 终止 None
        self.assertEqual(len(consumed_chunks_1), 5)
        self.assertEqual(consumed_chunks_1[0], b'A' * 64)
        self.assertEqual(consumed_chunks_1[1], b'B' * 64)
        self.assertEqual(consumed_chunks_1[2], b'\x00' * 64)
        self.assertEqual(consumed_chunks_1[3], b'\x00' * 64)
        self.assertIsNone(consumed_chunks_1[4])

        # Case 2: 10s queue.Empty（非 abort_event）且 data_size >= 100 时，
        # 不设置 cancel_event 也不设置 stop_event，并继续下一段
        stop_ev_2 = threading.Event()
        abort_ev_2 = threading.Event()
        seg_records_2 = []

        class _TransientEmptyQueue:
            def __init__(self):
                self._events = [
                    b'C' * 120,
                    queue.Empty(),
                    b'D' * 120,
                    None,
                ]

            def get(self, timeout=None):
                ev = self._events.pop(0)
                if isinstance(ev, Exception):
                    raise ev
                if ev is None:
                    stop_ev_2.set()
                return ev

        def _fake_upload_stream_2(vq_arg, file_name, *_args, cancel_event=None, **_kwargs):
            items = []
            while True:
                item = vq_arg.get(timeout=2)
                items.append(item)
                if item is None:
                    break
            seg_records_2.append({
                'file_name': file_name,
                'items': items,
                'cancelled': bool(cancel_event and cancel_event.is_set()),
                'stop_set_after_seg1': stop_ev_2.is_set() if len(seg_records_2) == 0 else None,
            })

        fake_bili_2 = MagicMock()
        fake_bili_2.upload_stream.side_effect = _fake_upload_stream_2
        with patch.object(sync_up_mod, 'BiliBili', return_value=fake_bili_2):
            u2 = sync_up_mod.BiliWebAsync(
                principal='',
                data={'title': 't', 'format_title': 't', 'name': 'n', 'url': 'https://cdn.example/live.flv'},
                video_queue=_TransientEmptyQueue(),
                submit_api='client',
                lines='AUTO',
            )
            u2.upload(total_size=256, stop_event=stop_ev_2, output_prefix='seg2', abort_event=abort_ev_2)

        self.assertEqual(len(seg_records_2), 2)
        self.assertEqual(seg_records_2[0]['file_name'], 'seg2_1.mkv')
        self.assertEqual(seg_records_2[0]['items'], [b'C' * 120, None])
        self.assertFalse(seg_records_2[0]['cancelled'])
        self.assertEqual(seg_records_2[1]['file_name'], 'seg2_2.mkv')
        self.assertEqual(seg_records_2[1]['items'], [b'D' * 120, None])
        self.assertFalse(seg_records_2[1]['cancelled'])

        # Case 3: 显式 abort_event 置位时，置位 segment_cancel_event 放弃合并并立即退出
        stop_ev_3 = threading.Event()
        abort_ev_3 = threading.Event()
        seg_records_3 = []

        class _AbortMidStreamQueue:
            def __init__(self):
                self._step = 0

            def get(self, timeout=None):
                self._step += 1
                if self._step == 1:
                    return b'E' * 120
                abort_ev_3.set()
                raise queue.Empty()

        def _fake_upload_stream_3(vq_arg, *_args, cancel_event=None, **_kwargs):
            items = []
            while True:
                item = vq_arg.get(timeout=2)
                items.append(item)
                if item is None:
                    break
            seg_records_3.append({
                'items': items,
                'cancelled': bool(cancel_event and cancel_event.is_set()),
            })

        fake_bili_3 = MagicMock()
        fake_bili_3.upload_stream.side_effect = _fake_upload_stream_3
        with patch.object(sync_up_mod, 'BiliBili', return_value=fake_bili_3):
            u3 = sync_up_mod.BiliWebAsync(
                principal='',
                data={'title': 't', 'format_title': 't', 'name': 'n', 'url': 'https://cdn.example/live.flv'},
                video_queue=_AbortMidStreamQueue(),
                submit_api='client',
                lines='AUTO',
            )
            u3.upload(total_size=256, stop_event=stop_ev_3, output_prefix='seg3', abort_event=abort_ev_3)

        self.assertEqual(len(seg_records_3), 1)
        self.assertTrue(seg_records_3[0]['cancelled'])
        self.assertTrue(stop_ev_3.is_set())

    def test_sync_downloader_reaps_streamlink_before_unregister(self):
        import io
        from biliup.engine.sync_downloader import SyncDownloader

        events = []

        class _MockStreamlinkProc:
            def __init__(self):
                self.stdout = self._CloseTracker()
                self.stderr = io.BytesIO(b'')
                self._alive = True

            class _CloseTracker:
                def close(self):
                    events.append('sl.stdout.close')

            def poll(self):
                return None if self._alive else 0

            def terminate(self):
                events.append('sl.terminate')

            def kill(self):
                events.append('sl.kill')
                self._alive = False

            def wait(self, timeout=None):
                events.append(f'sl.wait({timeout})')
                if timeout == 3:
                    raise subprocess.TimeoutExpired(cmd='streamlink', timeout=3)
                self._alive = False
                return 0

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                events.append('sl.__exit__')
                return False

        class _MockFFmpegProc:
            def __init__(self):
                self.stdout = io.BytesIO(b'chunkdata')
                self.stderr = io.BytesIO(b'')

            def wait(self, timeout=None):
                events.append('ff.wait')
                return 0

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                events.append('ff.__exit__')
                return False

        sl_proc = _MockStreamlinkProc()
        ff_proc = _MockFFmpegProc()
        procs = [sl_proc, ff_proc]

        vq = queue.SimpleQueue()
        sd = SyncDownloader(
            stream_url='https://example.test/live',
            headers={},
            segment_duration=60,
            max_file_size=10,
            output_prefix='seg',
            video_queue=vq,
            register_proc=lambda p: events.append('reg:sl' if p is sl_proc else 'reg:ff'),
            unregister_proc=lambda p: events.append('unreg:sl' if p is sl_proc else 'unreg:ff'),
        )

        with patch('biliup.engine.sync_downloader.subprocess.Popen', side_effect=lambda cmd, **kw: procs.pop(0)):
            ok = sd.run_streamlink_with_ffmpeg(['streamlink'], ['ffmpeg'], '-')

        self.assertTrue(ok)
        self.assertLess(events.index('sl.terminate'), events.index('unreg:sl'))
        self.assertLess(events.index('sl.kill'), events.index('unreg:sl'))
        self.assertLess(events.index('sl.wait(2)'), events.index('unreg:sl'))
        self.assertLess(events.index('unreg:sl'), events.index('sl.__exit__'))

    def test_bili_webup_sync_upload_stream_rechecks_cancel_and_chunk_timeout(self):
        import biliup.plugins.bili_webup_sync as sync_up_mod

        bili = sync_up_mod.BiliBili(sync_up_mod.Data())
        bili.database_row_id = 999
        bili._auto_os = {'os': 'upos', 'query': 'upcdn=tx', 'probe_url': '//upos.test'}
        cancel_ev = threading.Event()
        stop_ev = threading.Event()
        sync_up_mod.context['sync_downloader_map'] = {}

        fake_pre_resp = MagicMock()
        fake_pre_resp.json.return_value = {'chunk_size': 1024, 'endpoint': '//upos.test', 'endpoints': ['//upos.test']}

        async def _upload_that_cancels(*args, **kwargs):
            cancel_ev.set()
            return {'title': 'seg1', 'filename': 'f1', 'desc': ''}

        with patch.object(bili, '_BiliBili__session') as mock_sess, \
                patch.object(bili, 'upos_stream', side_effect=_upload_that_cancels), \
                patch.object(bili, 'submit') as mock_submit:
            mock_sess.get.return_value = fake_pre_resp
            bili.upload_stream(
                stream_queue=queue.SimpleQueue(),
                file_name='seg1.mkv',
                total_size=1024,
                stop_event=stop_ev,
                cancel_event=cancel_ev,
            )
            mock_submit.assert_not_called()
            self.assertNotIn('999', sync_up_mod.context['sync_downloader_map'])

        # upload_chunk_thread 透传 timeout=(15, 60) 且 cancel_event 置位时在退避等待中立即返回 None
        seen_timeouts = []
        chunk_cancel = threading.Event()

        def _fake_put(**kwargs):
            seen_timeouts.append(kwargs.get('timeout'))
            chunk_cancel.set()
            return SimpleNamespace(status_code=500)

        with patch.object(sync_up_mod.requests, 'put', side_effect=_fake_put):
            res = bili.upload_chunk_thread(
                url='https://upos.test/up',
                chunk=b'abc',
                params_clone={'chunk': 0},
                headers={},
                file_name='seg1.mkv',
                max_retries=3,
                backoff_factor=10,
                cancel_event=chunk_cancel,
            )
        self.assertIsNone(res)
        self.assertEqual(seen_timeouts, [(15, 60)])

    def test_pre_processor_enqueues_gen_and_process_rejects_reassigned_url(self):
        import biliup.app as app_mod
        import biliup.handler as handler_mod

        url_a = 'https://live.bilibili.com/9001'
        url_b = 'https://live.bilibili.com/9002'
        streamer_name = 'reassigned_streamer'
        config.data['streamers'] = {streamer_name: {'url': url_a}}
        old_pi = app_mod.context.get('PluginInfo')
        fake_pi = SimpleNamespace(
            url_status={url_a: 0, url_b: 0},
            inverted_index={url_a: streamer_name},
        )
        app_mod.context['PluginInfo'] = fake_pi
        try:
            events = list(handler_mod.pre_processor.__wrapped__(streamer_name, url_a))
            self.assertEqual(len(events), 1)
            ev = events[0]
            self.assertEqual(ev.type_, handler_mod.DOWNLOAD)
            self.assertEqual(len(ev.args), 3)
            self.assertEqual(ev.args[:2], (streamer_name, url_a))

            # 主播配置改为 url_b 后，旧事件 (streamer_name, url_a, gen) 不得以 B 的配置开录 A
            config.data['streamers'][streamer_name]['url'] = url_b
            with patch.object(handler_mod, 'biliup_download') as mock_dl, \
                    patch.object(handler_mod, 'check_timerange', return_value=True):
                out_events = list(handler_mod.process.__wrapped__(*ev.args))
            self.assertEqual(out_events, [])
            mock_dl.assert_not_called()
        finally:
            if old_pi is None:
                app_mod.context.pop('PluginInfo', None)
            else:
                app_mod.context['PluginInfo'] = old_pi

    def test_bilibili_penalty_lock_captures_prev_ts_right_before_write(self):
        room_id = '884422'
        bilibili_mod._BILIUP_PENALTY_STATE.pop(room_id, None)
        try:
            b1 = bilibili_mod.Bililive('alias_1', f'https://live.bilibili.com/{room_id}')

            async def _fake_get_stream(qn, proto, stype):
                # 模拟 b1 在 await 期间，另一个别名已写入了更新的 last_time
                with bilibili_mod._BILIUP_PENALTY_LOCK:
                    bilibili_mod._BILIUP_PENALTY_STATE[room_id] = {'level': 0, 'last_time': 5000.0}
                return {
                    10000: {'tx': {'url': {'host': 'https://tx.cdn', 'base_url': '/live.flv?', 'extra': 'cdn=tx'}}}
                }

            with patch.object(bilibili_mod.wbi, 'sign'), \
                    patch.object(bilibili_mod.wbi, 'key', 'test_wbi_key'), \
                    patch.object(bilibili_mod.client, 'get', new=AsyncMock(return_value=_make_bili_room_resp(room_id=int(room_id)))), \
                    patch.object(b1, 'update_wbi', new=AsyncMock()), \
                    patch.object(b1, 'check_login_status', new=AsyncMock(return_value=1)), \
                    patch.object(b1, 'aget_stream', side_effect=_fake_get_stream):
                ok = asyncio.run(b1.acheck_stream(is_check=False))
                self.assertTrue(ok)
                # b1 写入前重新读取了 prev_last_time=5000.0（而非 await 前的 0），回滚后应恢复为 5000.0 而非 0
                b1.on_non_upstream_abort()
                self.assertEqual(bilibili_mod._BILIUP_PENALTY_STATE[room_id]['last_time'], 5000.0)
        finally:
            bilibili_mod._BILIUP_PENALTY_STATE.pop(room_id, None)

    def test_ffmpeg_segment_download_advances_filename_on_rename_error_and_stops_on_enospc(self):
        import io

        class _DummySegDL(download_mod.DownloadBase):
            async def acheck_stream(self, is_check=False):
                return True

        # 1. 首段非满盘 rename 失败（FileExistsError）不触发回调，但仍推进文件名使第二段成功
        dl = _DummySegDL('seg_advance', 'https://example.test/seg_advance', suffix='flv')
        dl.raw_stream_url = 'https://cdn.example/live.flv'
        seg_0 = os.path.join(self._tmpdir.name, 'seg_0.flv')
        seg_1 = os.path.join(self._tmpdir.name, 'seg_1.flv')
        for seg_path in (seg_0, seg_1):
            with open(seg_path, 'wb') as f:
                f.write(b'A' * 2048)

        class _TwoSegProc:
            def __init__(self, args, **kwargs):
                self._lines = [f'{seg_0}\n'.encode('utf-8'), f'{seg_1}\n'.encode('utf-8'), b'']
                self.stdout = self
                self.stderr = io.BytesIO(b'')
                self.returncode = 0

            def readline(self):
                return self._lines.pop(0) if self._lines else b''

            def poll(self):
                return self.returncode

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return self.returncode

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        generated_calls = []
        name_seq = [
            os.path.join(self._tmpdir.name, 'out_0'),
            os.path.join(self._tmpdir.name, 'out_1'),
            os.path.join(self._tmpdir.name, 'out_2'),
        ]

        def _fake_gen_name(is_fmt=False):
            generated_calls.append(is_fmt)
            return name_seq[len(generated_calls) - 1]

        rename_attempts = []

        def _fake_rename(old, new):
            rename_attempts.append((old, new))
            if old == seg_0:
                raise FileExistsError(f'Target already exists: {new}')

        callbacks = []
        dl._DownloadBase__download_segment_callback = lambda fn: callbacks.append(fn)

        with patch.object(dl, 'gen_download_filename', side_effect=_fake_gen_name), \
                patch.object(dl._stop_event, 'wait', return_value=False), \
                patch('biliup.engine.download._rename_with_retry', side_effect=_fake_rename), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=lambda a, **kw: _TwoSegProc(a, **kw)):
            ok = dl.ffmpeg_segment_download()

        self.assertTrue(ok)
        self.assertFalse(dl._disk_full_triggered)
        self.assertEqual(generated_calls, [True, True, True])
        self.assertEqual(
            rename_attempts,
            [
                (seg_0, f"{os.path.join(self._tmpdir.name, 'out_0')}.flv"),
                (seg_1, f"{os.path.join(self._tmpdir.name, 'out_1')}.flv"),
            ],
        )
        self.assertEqual(callbacks, [f"{os.path.join(self._tmpdir.name, 'out_1')}.flv"])

        # 2. rename 抛 ENOSPC 时标记 _disk_full_triggered、发送优雅停止、不回调且返回 False
        dl_enospc = _DummySegDL('seg_enospc_stop', 'https://example.test/seg_enospc_stop', suffix='flv')
        dl_enospc.raw_stream_url = 'https://cdn.example/live.flv'
        seg_enospc = os.path.join(self._tmpdir.name, 'seg_enospc_stop.flv')
        with open(seg_enospc, 'wb') as f:
            f.write(b'B' * 2048)

        enospc_procs = []

        class _EnospcSegProc:
            def __init__(self, args, **kwargs):
                self._lines = [f'{seg_enospc}\n'.encode('utf-8'), b'']
                self.stdout = self
                self.stderr = io.BytesIO(b'')
                self.returncode = 0
                self.terminated = False
                enospc_procs.append(self)

            def readline(self):
                return self._lines.pop(0) if self._lines else b''

            def poll(self):
                return None if not self.terminated else 0

            def terminate(self):
                self.terminated = True

            def wait(self, timeout=None):
                self.terminated = True
                return 0

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        enospc_callbacks = []
        dl_enospc._DownloadBase__download_segment_callback = lambda fn: enospc_callbacks.append(fn)

        with patch.object(dl_enospc._stop_event, 'wait', return_value=False), \
                patch.object(dl_enospc, '_send_proc_graceful_stop', wraps=dl_enospc._send_proc_graceful_stop) as mock_graceful, \
                patch('biliup.engine.download._rename_with_retry', side_effect=OSError(errno.ENOSPC, 'No space left on device')), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=lambda a, **kw: _EnospcSegProc(a, **kw)):
            ok_enospc = dl_enospc.ffmpeg_segment_download()

        self.assertFalse(ok_enospc)
        self.assertTrue(dl_enospc._disk_full_triggered)
        self.assertEqual(enospc_callbacks, [])
        mock_graceful.assert_called_once_with(enospc_procs[0])
        self.assertTrue(enospc_procs[0].terminated)

    def test_sync_downloader_streamlink_cleanup_isolation_and_warning_log(self):
        import io
        from biliup.engine.sync_downloader import SyncDownloader

        # 1. streamlink_proc.stdout.close() 抛 OSError 时仍继续 terminate/wait/kill，并在回收后才注销
        events_1 = []

        class _CloseErrorStreamlinkProc:
            def __init__(self):
                self.stdout = self._FailingStdout()
                self.stderr = io.BytesIO(b'')
                self._alive = True

            class _FailingStdout:
                def close(self):
                    events_1.append('sl.stdout.close')
                    raise OSError('broken pipe on close')

            def poll(self):
                return None if self._alive else 0

            def terminate(self):
                events_1.append('sl.terminate')

            def kill(self):
                events_1.append('sl.kill')
                self._alive = False

            def wait(self, timeout=None):
                events_1.append(f'sl.wait({timeout})')
                if timeout == 3:
                    raise subprocess.TimeoutExpired(cmd='streamlink', timeout=3)
                self._alive = False
                return 0

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                events_1.append('sl.__exit__')
                return False

        class _SimpleFFmpegProc:
            def __init__(self, event_list):
                self._events = event_list
                self.stdout = io.BytesIO(b'chunkdata')
                self.stderr = io.BytesIO(b'')

            def wait(self, timeout=None):
                self._events.append('ff.wait')
                return 0

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                self._events.append('ff.__exit__')
                return False

        sl_1 = _CloseErrorStreamlinkProc()
        ff_1 = _SimpleFFmpegProc(events_1)
        procs_1 = [sl_1, ff_1]
        sd_1 = SyncDownloader(
            stream_url='https://example.test/live',
            headers={},
            segment_duration=60,
            max_file_size=10,
            output_prefix='seg',
            video_queue=queue.SimpleQueue(),
            register_proc=lambda p: events_1.append('reg:sl' if p is sl_1 else 'reg:ff'),
            unregister_proc=lambda p: events_1.append('unreg:sl' if p is sl_1 else 'unreg:ff'),
        )

        with patch('biliup.engine.sync_downloader.subprocess.Popen', side_effect=lambda cmd, **kw: procs_1.pop(0)):
            ok_1 = sd_1.run_streamlink_with_ffmpeg(['streamlink'], ['ffmpeg'], '-')

        self.assertTrue(ok_1)
        self.assertLess(events_1.index('sl.stdout.close'), events_1.index('sl.terminate'))
        self.assertLess(events_1.index('sl.terminate'), events_1.index('sl.wait(3)'))
        self.assertLess(events_1.index('sl.wait(3)'), events_1.index('sl.kill'))
        self.assertLess(events_1.index('sl.kill'), events_1.index('sl.wait(2)'))
        self.assertLess(events_1.index('sl.wait(2)'), events_1.index('unreg:sl'))
        self.assertLess(events_1.index('unreg:sl'), events_1.index('sl.__exit__'))

        # 2. streamlink_proc.terminate() 抛异常时记录 WARNING 日志且 finally 仍执行 _unregister_proc
        events_2 = []

        class _TerminateErrorStreamlinkProc:
            def __init__(self):
                self.stdout = io.BytesIO(b'')
                self.stderr = io.BytesIO(b'')

            def poll(self):
                return None

            def terminate(self):
                events_2.append('sl.terminate')
                raise OSError('terminate failed')

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                events_2.append('sl.__exit__')
                return False

        sl_2 = _TerminateErrorStreamlinkProc()
        ff_2 = _SimpleFFmpegProc(events_2)
        procs_2 = [sl_2, ff_2]
        sd_2 = SyncDownloader(
            stream_url='https://example.test/live',
            headers={},
            segment_duration=60,
            max_file_size=10,
            output_prefix='seg',
            video_queue=queue.SimpleQueue(),
            register_proc=lambda p: events_2.append('reg:sl' if p is sl_2 else 'reg:ff'),
            unregister_proc=lambda p: events_2.append('unreg:sl' if p is sl_2 else 'unreg:ff'),
        )

        with self.assertLogs('biliup.engine.sync_downloader', level='WARNING') as log_cm, \
                patch('biliup.engine.sync_downloader.subprocess.Popen', side_effect=lambda cmd, **kw: procs_2.pop(0)):
            ok_2 = sd_2.run_streamlink_with_ffmpeg(['streamlink'], ['ffmpeg'], '-')

        self.assertTrue(ok_2)
        self.assertTrue(any('清理 streamlink 进程失败' in msg for msg in log_cm.output))
        self.assertIn('unreg:sl', events_2)
        self.assertLess(events_2.index('sl.terminate'), events_2.index('unreg:sl'))
        self.assertLess(events_2.index('unreg:sl'), events_2.index('sl.__exit__'))


if __name__ == '__main__':
    unittest.main()
