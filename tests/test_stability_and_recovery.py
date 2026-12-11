import asyncio
import copy
import errno
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import httpx
import psutil
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import tests  # noqa: F401
import biliup.app as app_mod
import biliup.common.Daemon as daemon_mod
import biliup.common.util as util_mod
import biliup.Danmaku as danmaku_mod
import biliup.engine.download as download_mod
import biliup.handler as handler_mod
import biliup.plugins.bilibili as bilibili_mod
import biliup.plugins.douyin as douyin_mod
import biliup.plugins.douyu as douyu_mod
import biliup.plugins.huya as huya_mod
import biliup.plugins.twitch as twitch_mod
from biliup.config import config
from biliup.database.db import add_stream_info, get_file_list
from biliup.database.models import BaseModel
from biliup.engine.event import Event


def _make_room_resp(
    *,
    live_status=1,
    room_id=12345,
    live_start_time=1000,
    title='测试直播间',
    special_type=0,
):
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {
        'code': 0,
        'data': {
            'room_info': {
                'live_status': live_status,
                'cover': 'https://img.example/cover.jpg',
                'title': title,
                'room_id': room_id,
                'uid': 888,
                'live_start_time': live_start_time,
                'special_type': special_type,
            }
        },
    }
    return resp


class TestStabilityAndRecovery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        orig_cwd = os.getcwd()
        tmpdir = tempfile.TemporaryDirectory()
        self._tmpdir = tmpdir
        self.addCleanup(tmpdir.cleanup)
        os.chdir(tmpdir.name)
        self.addCleanup(os.chdir, orig_cwd)

        config_snapshot = {
            k: (v if k == 'PluginInfo' else copy.deepcopy(v))
            for k, v in config.data.items()
        }
        penalty_snapshot = copy.deepcopy(bilibili_mod._BILIUP_PENALTY_STATE)
        wbi_key_snapshot = bilibili_mod.wbi.key
        wbi_last_update_snapshot = bilibili_mod.wbi.last_update
        douyu_cache_snapshot = dict(douyu_mod._REAL_RID_CACHE)
        pending_snapshot = set(app_mod.pending_download_urls)
        has_plugin_info = 'PluginInfo' in app_mod.context
        plugin_info_snapshot = app_mod.context.get('PluginInfo')
        url_upload_snapshot = copy.deepcopy(app_mod.context.get('url_upload_count', {}))

        def _restore_shared_state():
            bilibili_mod._BILIUP_PENALTY_STATE.clear()
            bilibili_mod._BILIUP_PENALTY_STATE.update(penalty_snapshot)
            bilibili_mod.wbi.key = wbi_key_snapshot
            bilibili_mod.wbi.last_update = wbi_last_update_snapshot
            douyu_mod._REAL_RID_CACHE.clear()
            douyu_mod._REAL_RID_CACHE.update(douyu_cache_snapshot)
            app_mod.pending_download_urls.clear()
            app_mod.pending_download_urls.update(pending_snapshot)
            if has_plugin_info:
                app_mod.context['PluginInfo'] = plugin_info_snapshot
            else:
                app_mod.context.pop('PluginInfo', None)
            app_mod.context['url_upload_count'] = url_upload_snapshot
            config.data.clear()
            config.data.update(config_snapshot)

        self.addCleanup(_restore_shared_state)

        config.data.clear()
        config.data.update({
            'streamers': {},
            'url_upload_count': {},
            'upload_filename': [],
            'file_upload_count': {},
            'sync_downloader_map': {},
        })
        bilibili_mod._BILIUP_PENALTY_STATE.clear()
        douyu_mod._REAL_RID_CACHE.clear()
        app_mod.pending_download_urls.clear()
        app_mod.context['url_upload_count'] = {}

        db_file = os.path.join(tmpdir.name, 'test_stability.sqlite3')
        self._engine = create_engine(f'sqlite:///{db_file}', connect_args={'check_same_thread': False})
        self.addCleanup(self._engine.dispose)
        BaseModel.metadata.create_all(self._engine)
        self._TestSession = sessionmaker(bind=self._engine, autocommit=False)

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

    # 1. 非 B 站插件正常下播零重试
    def test_1_non_bilibili_plugins_offline_zero_retry(self):
        # Douyu 正常下播
        dy = douyu_mod.Douyu('dy_up', 'https://www.douyu.com/12345')
        offline_resp = MagicMock()
        offline_resp.raise_for_status = MagicMock()
        offline_resp.text = '{"room": {"show_status": 0, "videoLoop": 0, "room_name": "offline"}}'

        with patch('biliup.plugins.douyu._get_real_rid', return_value='12345'), \
                patch.object(douyu_mod.client, 'get', new=AsyncMock(return_value=offline_resp)) as dy_get, \
                patch('biliup.engine.download.time.sleep') as mock_sleep:
            info = self._run_with_bg_loop(dy.start)

        self.assertEqual(info['name'], 'dy_up')
        self.assertFalse(dy._retryable_failure)
        dy_get.assert_awaited_once()
        mock_sleep.assert_not_called()

        # Huya 正常下播
        hy = huya_mod.Huya('hy_up', 'https://www.huya.com/12345')
        with patch.object(
            hy,
            'get_room_profile',
            new=AsyncMock(return_value={'live': False, 'message': '未开播'}),
        ) as hy_profile, \
                patch('biliup.engine.download.time.sleep') as mock_sleep:
            info_hy = self._run_with_bg_loop(hy.start)

        self.assertEqual(info_hy['name'], 'hy_up')
        self.assertFalse(hy._retryable_failure)
        hy_profile.assert_awaited_once()
        mock_sleep.assert_not_called()

        # Douyin 正常下播
        dyin = douyin_mod.Douyin('dyin_up', 'https://live.douyin.com/12345')
        with patch.object(
            dyin,
            'get_web_room_info',
            new=AsyncMock(return_value={'data': {'user': {'sec_uid': 'u1'}, 'data': [{'status': 4}]}}),
        ), \
                patch.object(douyin_mod.DouyinUtils, 'get_ttwid', return_value='t'), \
                patch('biliup.engine.download.time.sleep') as mock_sleep:
            info_dyin = self._run_with_bg_loop(dyin.start)
        self.assertEqual(info_dyin['name'], 'dyin_up')
        self.assertFalse(dyin._retryable_failure)
        mock_sleep.assert_not_called()

        # Twitch 正常下播
        tw = twitch_mod.Twitch('tw_up', 'https://www.twitch.tv/someuser')
        with patch.object(
            twitch_mod.TwitchUtils,
            'post_gql',
            new=AsyncMock(return_value={'data': {'user': {'stream': None}}}),
        ), \
                patch('biliup.engine.download.time.sleep') as mock_sleep:
            info_tw = self._run_with_bg_loop(tw.start)
        self.assertEqual(info_tw['name'], 'tw_up')
        self.assertFalse(tw._retryable_failure)
        mock_sleep.assert_not_called()

    # 2. run() 抛异常不死循环 + check_areablock 空值防护
    async def test_2_run_exception_no_infinite_loop_and_check_areablock_null_safe(self):
        # check_areablock 空值/缺失防护
        self.assertTrue(bilibili_mod.check_areablock({'playurl_info': None}))
        self.assertTrue(bilibili_mod.check_areablock({'playurl_info': {'playurl': None}}))
        self.assertTrue(bilibili_mod.check_areablock({}))
        self.assertTrue(bilibili_mod.check_areablock(None))
        self.assertFalse(bilibili_mod.check_areablock({'playurl_info': {'playurl': {'stream': []}}}))

        bili = bilibili_mod.Bililive('bili_area', 'https://live.bilibili.com/12345')
        bili._Bililive__real_room_id = 12345
        with patch.object(bili, 'get_play_info', new=AsyncMock(return_value={'playurl_info': None})):
            self.assertEqual(await bili.aget_stream(10000, 'stream', 0), {})

        # run() 抛未捕获异常时 start() 将 ret 置 False 并立即退出（不 3s 死循环）
        class CrashDownloader(download_mod.DownloadBase):
            def __init__(self):
                super().__init__('crash_up', 'https://example.com/1', suffix='flv')
                self.close_calls = 0
                self.success_calls = 0

            async def acheck_stream(self, is_check=False):
                return True

            def close(self):
                self.close_calls += 1

            def download_success_callback(self):
                self.success_calls += 1

        dl = CrashDownloader()
        dl.is_download = True
        dl.run = MagicMock(side_effect=RuntimeError('unhandled crash'))
        with patch('biliup.engine.download.SessionLocal', self._TestSession), \
                patch('biliup.engine.download.time.sleep') as mock_sleep:
            stream_info = dl.start()

        self.assertEqual(stream_info['name'], 'crash_up')
        dl.run.assert_called_once()
        self.assertEqual(dl.close_calls, 1)
        self.assertEqual(dl.success_calls, 0)
        mock_sleep.assert_not_called()

    # 3. B 站断流 / ConnectTimeout / 瞬时全 CDN 404 会话内自愈，且真实下播零延迟退出
    def test_3_bilibili_in_session_retry_recovery_and_zero_delay_offline(self):
        stream_ok = {
            10000: {
                'tx': {'url': {'host': 'https://tx.example', 'base_url': '/live_1.flv?', 'extra': 'cdn=tx'}},
            }
        }

        # 3a. ConnectTimeout -> 重试恢复 -> 真实下播 (live_status == 0) 零延迟退出
        bili = bilibili_mod.Bililive('bili_heal', 'https://live.bilibili.com/12345')
        bili.bili_cdn_fallback = True
        responses = [
            httpx.ConnectTimeout('connect timed out'),
            _make_room_resp(live_status=1, room_id=12345, live_start_time=1000),
            _make_room_resp(live_status=0, room_id=12345, live_start_time=1000),
        ]
        with patch.object(bilibili_mod.wbi, 'sign'), \
                patch.object(bilibili_mod.wbi, 'key', 'test_wbi_key'), \
                patch.object(bilibili_mod.client, 'get', new=AsyncMock(side_effect=responses)), \
                patch.object(bili, 'update_wbi', new=AsyncMock()), \
                patch.object(bili, 'check_login_status', new=AsyncMock(return_value=1)), \
                patch.object(bili, 'aget_stream', new=AsyncMock(return_value=stream_ok)), \
                patch.object(bili, 'acheck_url_healthy', new=AsyncMock(return_value='https://tx.example/live_1.flv?cdn=tx')), \
                patch.object(bili, 'download', return_value=True) as mock_dl, \
                patch.object(bili._stop_event, 'wait', return_value=False) as mock_wait:
            self._run_with_bg_loop(bili.start)

        mock_dl.assert_called_once()
        self.assertEqual(mock_wait.call_args_list, [call(5)])
        self.assertIsNone(bili.raw_stream_url)
        self.assertFalse(bili._retryable_failure)

        # 3b. 断流 (download -> False) -> 瞬时全 CDN 404 -> 恢复录制 -> 真实下播
        bilibili_mod._BILIUP_PENALTY_STATE.clear()
        bili2 = bilibili_mod.Bililive('bili_drop', 'https://live.bilibili.com/12346')
        bili2.bili_cdn_fallback = True
        room_resps = [
            _make_room_resp(live_status=1, room_id=12346, live_start_time=2000),
            _make_room_resp(live_status=1, room_id=12346, live_start_time=2000),
            _make_room_resp(live_status=1, room_id=12346, live_start_time=2000),
            _make_room_resp(live_status=0, room_id=12346, live_start_time=2000),
        ]
        health_results = [
            'https://tx.example/live_1.flv?cdn=tx',  # 第 1 轮成功
            None,                                     # 第 2 轮全 CDN 404
            'https://tx.example/live_1.flv?cdn=tx',  # 第 3 轮恢复
        ]
        dl_results = [False, True]  # 第 1 轮中途断流，第 3 轮正常完成
        with patch.object(bilibili_mod.wbi, 'sign'), \
                patch.object(bilibili_mod.wbi, 'key', 'test_wbi_key'), \
                patch.object(bilibili_mod.client, 'get', new=AsyncMock(side_effect=room_resps)), \
                patch.object(bili2, 'update_wbi', new=AsyncMock()), \
                patch.object(bili2, 'check_login_status', new=AsyncMock(return_value=1)), \
                patch.object(bili2, 'aget_stream', new=AsyncMock(return_value=stream_ok)), \
                patch.object(bili2, 'acheck_url_healthy', new=AsyncMock(side_effect=health_results)), \
                patch.object(bili2, 'download', side_effect=dl_results) as mock_dl2, \
                patch.object(bili2._stop_event, 'wait', return_value=False) as mock_wait2:
            self._run_with_bg_loop(bili2.start)

        self.assertEqual(mock_dl2.call_count, 2)
        self.assertEqual(mock_wait2.call_args_list, [call(5), call(10)])
        # 第 2 轮仅因校验失败（未下载），第 3 轮跳过惩罚升级，因此 level 只从 0->1 升过一次（在第 2 轮进入时）
        self.assertEqual(bilibili_mod._BILIUP_PENALTY_STATE['12346']['level'], 1)

        # 3c. _mesio_soft_triggered 为 True 时立即退出，不触发重试
        bili3 = bilibili_mod.Bililive('bili_soft', 'https://live.bilibili.com/12347')
        def _soft_dl():
            bili3._mesio_soft_triggered = True
            return False

        with patch.object(bilibili_mod.wbi, 'sign'), \
                patch.object(bilibili_mod.wbi, 'key', 'test_wbi_key'), \
                patch.object(bilibili_mod.client, 'get', new=AsyncMock(return_value=_make_room_resp(live_status=1, room_id=12347))), \
                patch.object(bili3, 'update_wbi', new=AsyncMock()), \
                patch.object(bili3, 'check_login_status', new=AsyncMock(return_value=1)), \
                patch.object(bili3, 'aget_stream', new=AsyncMock(return_value=stream_ok)), \
                patch.object(bili3, 'download', side_effect=_soft_dl), \
                patch.object(bili3._stop_event, 'wait', return_value=False) as mock_wait3:
            info_soft = self._run_with_bg_loop(bili3.start)

        self.assertTrue(info_soft['disk_soft_triggered'])
        mock_wait3.assert_not_called()

        # 3d. 连续重试达到 in_session_retry_max=4 上限后按 (5, 10, 15, 20) 退避并退出
        bili4 = bilibili_mod.Bililive('bili_cap', 'https://live.bilibili.com/12348')
        with patch.object(bilibili_mod.wbi, 'sign'), \
                patch.object(bilibili_mod.wbi, 'key', 'test_wbi_key'), \
                patch.object(bilibili_mod.client, 'get', new=AsyncMock(side_effect=httpx.ConnectTimeout('still down'))), \
                patch.object(bili4, 'update_wbi', new=AsyncMock()), \
                patch.object(bili4._stop_event, 'wait', return_value=False) as mock_wait4:
            self._run_with_bg_loop(bili4.start)
        self.assertEqual(mock_wait4.call_args_list, [call(5), call(10), call(15), call(20)])

        # 3e. hls_fmp4 在等待窗口内未拿到流时设置 _retryable_failure = True
        bili5 = bilibili_mod.Bililive('bili_hls_wait', 'https://live.bilibili.com/12349')
        bili5.bili_protocol = 'hls_fmp4'
        bili5.bili_hls_transcode_timeout = 120
        now_ts = int(time.time())
        with patch.object(bilibili_mod.wbi, 'sign'), \
                patch.object(bilibili_mod.wbi, 'key', 'test_wbi_key'), \
                patch.object(bilibili_mod.client, 'get', new=AsyncMock(return_value=_make_room_resp(live_status=1, room_id=12349, live_start_time=now_ts))), \
                patch.object(bili5, 'update_wbi', new=AsyncMock()), \
                patch.object(bili5, 'check_login_status', new=AsyncMock(return_value=1)), \
                patch.object(bili5, 'aget_stream', new=AsyncMock(return_value={})):
            ok_hls = asyncio.run(bili5.acheck_stream(is_check=False))
        self.assertFalse(ok_hls)
        self.assertTrue(bili5._retryable_failure)

    # 4. _RetryingAsyncClient 代理保留与建连重试
    async def test_4_retrying_async_client_preserves_env_proxies_and_retries_connect(self):
        clean_env = {
            k: v for k, v in os.environ.items()
            if k.lower() not in {'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy'}
        }
        clean_env.update({
            'HTTPS_PROXY': 'http://127.0.0.1:10808',
            'NO_PROXY': 'direct.example.com',
        })
        with patch.dict(os.environ, clean_env, clear=True):
            c = util_mod._RetryingAsyncClient(
                http2=True,
                follow_redirects=True,
                timeout=util_mod.DEFAULT_TIMEOUT,
                limits=util_mod.DEFAULT_CONNECTION_LIMITS,
            )
        try:
            self.assertTrue(c.trust_env)
            mount_summary = {p.pattern: type(t).__name__ for p, t in c._mounts.items()}
            self.assertEqual(mount_summary.get('all://*direct.example.com'), 'NoneType')
            self.assertIn('https://', mount_summary)
            self.assertNotEqual(mount_summary['https://'], 'NoneType')

            req = c.build_request('GET', 'https://direct.example.com/ok')
            ok_resp = httpx.Response(200, request=req, text='ok')
            with patch.object(
                httpx.AsyncClient,
                'send',
                new=AsyncMock(side_effect=[httpx.ConnectTimeout('t1'), httpx.ConnectError('c2'), ok_resp]),
            ) as super_send, \
                    patch.object(util_mod.asyncio, 'sleep', new=AsyncMock()) as sleep_mock:
                resp = await c.send(req)

            self.assertEqual(resp.status_code, 200)
            self.assertEqual(super_send.await_count, 3)
            self.assertEqual(sleep_mock.await_args_list, [call(0.5), call(1.0)])

            # 非建连异常 (ReadTimeout) 不应重试
            with patch.object(
                httpx.AsyncClient,
                'send',
                new=AsyncMock(side_effect=httpx.ReadTimeout('read timed out')),
            ) as super_send_rt, \
                    patch.object(util_mod.asyncio, 'sleep', new=AsyncMock()) as sleep_mock_rt:
                with self.assertRaises(httpx.ReadTimeout):
                    await c.send(req)
            self.assertEqual(super_send_rt.await_count, 1)
            sleep_mock_rt.assert_not_awaited()
        finally:
            await c.aclose()

    # 5. DanmakuClient 初始化竞态与保存超时
    def test_5_danmaku_client_init_race_and_save_timeout(self):
        # 5a. 开启弹幕后 download() 毫秒级失败调用 stop() 不抛 AttributeError
        dm = danmaku_mod.DanmakuClient('https://live.bilibili.com/12345', 'dm_race', {'room_id': 12345, 'uid': 0})

        async def _slow_ws(*_args, **_kwargs):
            await asyncio.sleep(0.2)
            raise RuntimeError('ws failed')

        with patch.object(danmaku_mod.Bilibili, 'get_ws_info', side_effect=_slow_ws):
            dm.start()
            # start() 返回时队列与循环已就绪，立即 stop() 不得抛 AttributeError
            dm.stop()

        # 等待后台协程退出
        deadline = time.monotonic() + 3.0
        while dm._DanmakuClient__record_task is not None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertIsNone(dm._DanmakuClient__record_task)

        # DownloadBase.run() 开启弹幕且 download() 毫秒级失败，finally 调用 stop() 不抛异常
        bili_dm = bilibili_mod.Bililive('dm_dl', 'https://live.bilibili.com/12345')
        bili_dm.bilibili_danmaku = True
        bili_dm.room_title = 'dm_title'
        with self._TestSession() as db:
            bili_dm.database_row_id = add_stream_info(db, bili_dm.fname, bili_dm.url, time.localtime())
        with patch.object(danmaku_mod.Bilibili, 'get_ws_info', side_effect=_slow_ws), \
                patch.object(bili_dm, 'acheck_stream', new=AsyncMock(return_value=True)), \
                patch.object(bili_dm, 'download', return_value=False):
            run_dm_ret = self._run_with_bg_loop(bili_dm.run)
        self.assertFalse(run_dm_ret)
        self.assertIsNone(bili_dm.danmaku)

        # 5b. 活动态下 save() 通过 call_soon_threadsafe 正常完成回调；任务已结束时 save() 立即返回不死锁
        dm_active = danmaku_mod.DanmakuClient('https://live.bilibili.com/12345', 'dm_active', {'room_id': 12345, 'uid': 0})
        with patch.object(danmaku_mod.Bilibili, 'get_ws_info', side_effect=_slow_ws):
            dm_active.start()
            dm_active.save('saved_dm.xml')
            dm_active.stop()
        deadline = time.monotonic() + 3.0
        while dm_active._DanmakuClient__record_task is not None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertIsNone(dm_active._DanmakuClient__record_task)

        dm.save('ended_dm.xml')

        # 若 record_task 存活但消费端无法回调，done_event.wait(timeout=10) 超时告警不永久阻塞
        dm_hang = danmaku_mod.DanmakuClient('https://live.bilibili.com/12345', 'dm_hang', {'room_id': 12345})
        fake_task = MagicMock()
        fake_task.done.return_value = False
        fake_loop = MagicMock()
        fake_loop.is_closed.return_value = False
        fake_queue = MagicMock()
        dm_hang._DanmakuClient__record_task = fake_task
        dm_hang._DanmakuClient__loop = fake_loop
        dm_hang._DanmakuClient__dm_queue = fake_queue

        wait_timeouts = []
        orig_event_cls = threading.Event

        class _FastTimeoutEvent:
            def __init__(self):
                self._ev = orig_event_cls()

            def set(self):
                self._ev.set()

            def wait(self, timeout=None):
                wait_timeouts.append(timeout)
                return False

        with patch.object(danmaku_mod.threading, 'Event', _FastTimeoutEvent):
            with self.assertLogs('biliup', level='WARNING') as warn_logs:
                dm_hang.save('hang_dm.xml')

        self.assertEqual(wait_timeouts, [10])
        self.assertTrue(any('弹幕保存超时' in msg for msg in warn_logs.output))

    # 6. ffmpeg_download 中途断流保留 .flv 与弹幕 + handler.process 状态时序
    def test_6_ffmpeg_interrupted_keeps_flv_and_danmaku_and_process_status_order(self):
        # 6a. ffmpeg returncode=1 且 .part > 0 时重命名为 .flv 并触发 danmaku.save() 与 DB 登记
        class DummyFFmpegDL(download_mod.DownloadBase):
            async def acheck_stream(self, is_check=False):
                return True

        dl = DummyFFmpegDL('ff_up', 'https://live.bilibili.com/123', suffix='flv')
        dl.raw_stream_url = 'https://cdn.example/live.flv'
        dl.filename_prefix = 'interrupted_seg'
        dl.danmaku = MagicMock()
        with self._TestSession() as db:
            dl.database_row_id = add_stream_info(db, dl.fname, dl.url, time.localtime())

        def fake_popen_err(cmd, **kwargs):
            part_path = cmd[-1]
            with open(part_path, 'wb') as f:
                f.write(b'PARTIAL_FLV_DATA' * 128)
            proc = MagicMock()
            proc.stdout.readline.return_value = b''
            proc.returncode = 1
            proc.__enter__.return_value = proc
            proc.__exit__.return_value = False
            return proc

        with patch('biliup.engine.download.SessionLocal', self._TestSession), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=fake_popen_err):
            ret = dl.ffmpeg_download()

        for t in dl.segment_processor_thread:
            t.join(timeout=5)

        self.assertFalse(ret)
        self.assertFalse(os.path.exists('interrupted_seg.flv.part'))
        self.assertTrue(os.path.isfile('interrupted_seg.flv'))
        dl.danmaku.save.assert_called_once_with('interrupted_seg.xml')
        with self._TestSession() as db:
            self.assertEqual(get_file_list(db, dl.database_row_id), ['interrupted_seg.flv'])

        # 6b. handler.process 在 UPLOAD 事件派发时 url_status[url] 已不再是 1
        streamer = 'proc_order_up'
        url = 'https://live.bilibili.com/999001'
        config['streamers'] = {streamer: {'url': url}}
        pi = SimpleNamespace(url_status={url: 0}, inverted_index={url: streamer})
        app_mod.context['PluginInfo'] = pi
        app_mod.pending_download_urls.add(url)

        observed = []

        def fake_biliup_download(n, u, cfg):
            observed.append(('in_download', pi.url_status[url]))
            return {'name': n, 'url': u, 'title': 't'}

        def capture_send_event(ev):
            observed.append(('on_send_event', ev.type_, pi.url_status[url], url in app_mod.pending_download_urls))

        with patch.object(handler_mod, 'biliup_download', side_effect=fake_biliup_download), \
                patch.object(handler_mod, 'check_timerange', return_value=True), \
                patch.object(handler_mod.event_manager, 'send_event', side_effect=capture_send_event):
            handler_mod.process(Event(handler_mod.DOWNLOAD, (streamer, url)))

        self.assertEqual(
            observed,
            [
                ('in_download', 1),
                ('on_send_event', handler_mod.UPLOAD, 0, False),
            ],
        )

    # 7. bili_cdn_fallback 有序去重 + FLV 多跳 302 + aget_stream 按协议/封装精确匹配
    async def test_7_cdn_fallback_dedup_flv_multihop_302_and_aget_stream_strict_filter(self):
        # 7a. bili_api_list 默认重复去重
        bili = bilibili_mod.Bililive('bili_cdn', 'https://live.bilibili.com/777')
        self.assertEqual(bili.bili_api_list, [bilibili_mod.OFFICIAL_API])

        # 7b. aget_stream 严格按 protocol_name / format_name 筛选且合并同封装多 codec CDN（不覆盖优先级）
        bili._Bililive__real_room_id = 777
        hls_only_play_info = {
            'playurl_info': {
                'playurl': {
                    'stream': [
                        {
                            'protocol_name': 'http_hls',
                            'format': [
                                {
                                    'format_name': 'fmp4',
                                    'codec': [
                                        {
                                            'current_qn': 10000,
                                            'base_url': '/hls/live_777.m3u8?',
                                            'url_info': [{'host': 'https://hls.cdn', 'extra': 'cdn=tx'}],
                                        }
                                    ],
                                }
                            ],
                        }
                    ]
                }
            }
        }
        with patch.object(bili, 'get_play_info', new=AsyncMock(return_value=hls_only_play_info)):
            # 不得把 http_hls 混入 stream 分支
            self.assertEqual(await bili.aget_stream(10000, 'stream', 0), {})

        multi_codec_play_info = {
            'playurl_info': {
                'playurl': {
                    'stream': [
                        {
                            'protocol_name': 'http_hls',
                            'format': [
                                {
                                    'format_name': 'fmp4',
                                    'codec': [
                                        {
                                            'current_qn': 10000,
                                            'base_url': '/hls.m3u8?',
                                            'url_info': [{'host': 'https://hls.cdn', 'extra': 'cdn=tx'}],
                                        }
                                    ],
                                }
                            ],
                        },
                        {
                            'protocol_name': 'http_stream',
                            'format': [
                                {
                                    'format_name': 'fmp4',
                                    'codec': [
                                        {
                                            'current_qn': 10000,
                                            'base_url': '/wrong.m4s?',
                                            'url_info': [{'host': 'https://wrong.cdn', 'extra': 'cdn=wrong'}],
                                        }
                                    ],
                                },
                                {
                                    'format_name': 'flv',
                                    'codec': [
                                        {
                                            'current_qn': 10000,
                                            'base_url': '/live_777.flv?',
                                            'url_info': [
                                                {'host': 'https://tx-primary.cdn', 'extra': 'cdn=tx'},
                                                {'host': 'https://ali.cdn', 'extra': 'cdn=ali'},
                                            ],
                                        },
                                        {
                                            'current_qn': 10000,
                                            'base_url': '/live_777_alt.flv?',
                                            'url_info': [
                                                {'host': 'https://tx-secondary.cdn', 'extra': 'cdn=tx'},
                                                {'host': 'https://hw.cdn', 'extra': 'cdn=hw'},
                                            ],
                                        },
                                    ],
                                },
                            ],
                        },
                    ]
                }
            }
        }
        with patch.object(bili, 'get_play_info', new=AsyncMock(return_value=multi_codec_play_info)):
            merged = await bili.aget_stream(10000, 'stream', 0)

        self.assertEqual(set(merged[10000].keys()), {'tx', 'ali', 'hw'})
        self.assertEqual(merged[10000]['tx']['url']['host'], 'https://tx-primary.cdn')

        # 7c. bili_cdn_fallback 有序去重且失败首节点不重测
        bili.bili_cdn = ['hw', 'missing', 'hw', 'tx']
        bili.bili_cdn_fallback = True
        probed_urls = []

        async def _fake_health(url):
            probed_urls.append(url)
            if 'tx-primary.cdn' in url:
                return url
            return None

        with patch.object(bilibili_mod.wbi, 'sign'), \
                patch.object(bilibili_mod.wbi, 'key', 'test_wbi_key'), \
                patch.object(bilibili_mod.client, 'get', new=AsyncMock(return_value=_make_room_resp(live_status=1, room_id=777))), \
                patch.object(bili, 'update_wbi', new=AsyncMock()), \
                patch.object(bili, 'check_login_status', new=AsyncMock(return_value=1)), \
                patch.object(bili, 'aget_stream', new=AsyncMock(return_value=merged)), \
                patch.object(bili, 'acheck_url_healthy', side_effect=_fake_health):
            self.assertTrue(await bili.acheck_stream(is_check=False))

        self.assertEqual(
            probed_urls,
            [
                'https://hw.cdn/live_777_alt.flv?cdn=hw',
                'https://tx-primary.cdn/live_777.flv?cdn=tx',
            ],
        )
        self.assertEqual(bili.raw_stream_url, 'https://tx-primary.cdn/live_777.flv?cdn=tx')

        # 7d. acheck_url_healthy 支持 FLV 多跳 302 且使用短探活超时
        stream_timeouts = []
        stream_resps = [
            (302, {'Location': 'https://hop1.example/s.flv'}),
            (302, {'Location': 'https://hop2.example/s.flv'}),
            (200, {}),
        ]

        class _FakeStreamResp:
            def __init__(self, status_code, headers):
                self._resp = MagicMock()
                self._resp.status_code = status_code
                self._resp.headers = headers
                self._resp.raise_for_status = MagicMock()

            async def __aenter__(self):
                return self._resp

            async def __aexit__(self, exc_type, exc, tb):
                return False

        def _fake_stream(method, url, **kwargs):
            stream_timeouts.append(kwargs.get('timeout'))
            status_code, headers = stream_resps.pop(0)
            return _FakeStreamResp(status_code, headers)

        with patch.object(download_mod.client, 'stream', side_effect=_fake_stream):
            healthy_flv = await bili.acheck_url_healthy('https://entry.example/s.flv')

        self.assertEqual(healthy_flv, 'https://hop2.example/s.flv')
        self.assertEqual(len(stream_timeouts), 3)
        expected_timeout = httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0)
        self.assertEqual(stream_timeouts[0], expected_timeout)

        # 7e. m3u8 探活同样传入短探活超时，且 hls_fmp4 缺失原画时跳过该格式条目
        get_timeouts = []

        async def _fake_m3u8_get(url, **kwargs):
            get_timeouts.append(kwargs.get('timeout'))
            resp = MagicMock()
            resp.status_code = 200
            resp.text = '#EXTM3U\n#EXT-X-TARGETDURATION:10\n'
            resp.url = url
            resp.headers = {}
            resp.raise_for_status = MagicMock()
            return resp

        with patch.object(download_mod.client, 'get', side_effect=_fake_m3u8_get):
            healthy_m3u8 = await bili.acheck_url_healthy('https://entry.example/s.m3u8')
        self.assertEqual(healthy_m3u8, 'https://entry.example/s.m3u8')
        self.assertEqual(get_timeouts, [expected_timeout])

        fmp4_no_origin_info = {
            'playurl_info': {
                'playurl': {
                    'stream': [
                        {
                            'protocol_name': 'http_hls',
                            'format': [
                                {
                                    'format_name': 'fmp4',
                                    'codec': [
                                        {
                                            'current_qn': 400,
                                            'base_url': '/400.m3u8?',
                                            'url_info': [{'host': 'https://h', 'extra': 'cdn=tx'}],
                                        }
                                    ],
                                }
                            ],
                        }
                    ]
                }
            }
        }
        with patch.object(bili, 'get_play_info', new=AsyncMock(return_value=fmp4_no_origin_info)):
            self.assertEqual(await bili.aget_stream(10000, 'hls_fmp4', 0), {})

    # 8. 开播首轮失败不跳过 bili_wait_transcode + 原画 m3u8 断流不复用旧 URL + 临时回退 ffmpeg 空配置兜底与 3 次退避
    async def test_8_deferred_live_start_time_m3u8_clear_and_ffmpeg_recheck_cap(self):
        # 8a. 开播首轮 CDN 404 后 live_start_time 不更新，次轮仍触发 bili_wait_transcode
        bili = bilibili_mod.Bililive('bili_wt', 'https://live.bilibili.com/88801')
        bili.bili_qn = 400
        bili.bili_wait_transcode = True
        bili.bili_wait_transcode_timeout = 120
        bili.bili_cdn_fallback = True
        self.assertEqual(bili.live_start_time, 0)

        stream_10000 = {10000: {'tx': {'url': {'host': 'https://tx.cdn', 'base_url': '/10000.flv?', 'extra': 'cdn=tx'}}}}
        stream_400 = {400: {'tx': {'url': {'host': 'https://tx.cdn', 'base_url': '/400.flv?', 'extra': 'cdn=tx'}}}}
        room_resp = _make_room_resp(live_status=1, room_id=88801, live_start_time=5000)

        with patch.object(bilibili_mod.wbi, 'sign'), \
                patch.object(bilibili_mod.wbi, 'key', 'test_wbi_key'), \
                patch.object(bilibili_mod.client, 'get', new=AsyncMock(return_value=room_resp)), \
                patch.object(bili, 'update_wbi', new=AsyncMock()), \
                patch.object(bili, 'check_login_status', new=AsyncMock(return_value=1)):
            # 首轮 CDN 404
            with patch.object(bili, 'aget_stream', new=AsyncMock(return_value=stream_400)), \
                    patch.object(bili, 'acheck_url_healthy', new=AsyncMock(return_value=None)):
                self.assertFalse(await bili.acheck_stream(is_check=False))
                self.assertTrue(bili._retryable_failure)
                self.assertEqual(bili.live_start_time, 0)

            # 次轮仍然识别为 is_new_live，进入等待转码并在转码就绪后成功更新 live_start_time
            with patch.object(bili, 'aget_stream', new=AsyncMock(side_effect=[stream_10000, stream_400])), \
                    patch.object(bili, 'acheck_url_healthy', new=AsyncMock(return_value='https://tx.cdn/400.flv?cdn=tx')), \
                    patch.object(bilibili_mod.asyncio, 'sleep', new=AsyncMock()) as sleep_mock:
                self.assertTrue(await bili.acheck_stream(is_check=False))
                sleep_mock.assert_awaited_once_with(15)
                self.assertEqual(bili.live_start_time, 5000)

        # 8b. 原画 m3u8 复用成功刷新 last_time；断流后清空 raw_stream_url，不复用旧 URL
        bilibili_mod._BILIUP_PENALTY_STATE.clear()
        bili_m3u8 = bilibili_mod.Bililive('bili_m3u8', 'https://live.bilibili.com/88802')
        bili_m3u8.bili_qn = 10000
        bili_m3u8.live_start_time = 5000
        bili_m3u8.raw_stream_url = 'https://old.cdn/live_old.m3u8?e=1'
        with patch.object(bilibili_mod.wbi, 'sign'), \
                patch.object(bilibili_mod.wbi, 'key', 'test_wbi_key'), \
                patch.object(bilibili_mod.client, 'get', new=AsyncMock(return_value=_make_room_resp(live_status=1, room_id=88802, live_start_time=5000))), \
                patch.object(bili_m3u8, 'update_wbi', new=AsyncMock()), \
                patch.object(bili_m3u8, 'check_login_status', new=AsyncMock(return_value=1)), \
                patch.object(bili_m3u8, 'acheck_url_healthy', new=AsyncMock(return_value='https://old.cdn/live_old.m3u8?e=1')) as reuse_health_mock, \
                patch.object(bili_m3u8, 'download', return_value=False):
            run_ret = self._run_with_bg_loop(bili_m3u8.run)

        self.assertFalse(run_ret)
        reuse_health_mock.assert_awaited_once_with('https://old.cdn/live_old.m3u8?e=1')
        self.assertIsNone(bili_m3u8.raw_stream_url)
        self.assertTrue(bili_m3u8._retryable_failure)
        self.assertGreater(bilibili_mod._BILIUP_PENALTY_STATE['88802']['last_time'], 0)

        # 断流后下一轮校验不得复用已清空的旧 URL，必须走 aget_stream 重新拉流
        with patch.object(bilibili_mod.wbi, 'sign'), \
                patch.object(bilibili_mod.wbi, 'key', 'test_wbi_key'), \
                patch.object(bilibili_mod.client, 'get', new=AsyncMock(return_value=_make_room_resp(live_status=1, room_id=88802, live_start_time=5000))), \
                patch.object(bili_m3u8, 'update_wbi', new=AsyncMock()), \
                patch.object(bili_m3u8, 'check_login_status', new=AsyncMock(return_value=1)), \
                patch.object(bili_m3u8, 'acheck_url_healthy', new=AsyncMock()) as health_after_clear, \
                patch.object(bili_m3u8, 'aget_stream', new=AsyncMock(return_value=stream_10000)) as aget_after_clear:
            self.assertTrue(await bili_m3u8.acheck_stream(is_check=False))
        health_after_clear.assert_not_awaited()
        aget_after_clear.assert_awaited_once()
        self.assertEqual(bili_m3u8.raw_stream_url, 'https://tx.cdn/10000.flv?cdn=tx')

        # 8c. bili_transcode_recheck_segment_time="" 时前 3 段用 10 分钟、第 4 段退回原始 segment_time
        config['bili_transcode_recheck_segment_time'] = ''
        config['bili_transcode_recheck_max_segments'] = ''
        bili_fb = bilibili_mod.Bililive('bili_fb', 'https://live.bilibili.com/88803')
        bili_fb.downloader = 'mesio'
        bili_fb.bili_qn = 250
        bili_fb.bili_transcode_fallback_ffmpeg = True
        bili_fb.segment_time = '01:00:00'

        recorded_to_args = []

        def _fake_ff_popen(cmd, **kwargs):
            if '-to' in cmd:
                recorded_to_args.append(cmd[cmd.index('-to') + 1])
            else:
                recorded_to_args.append(None)
            proc = MagicMock()
            proc.stdout.readline.return_value = b''
            proc.returncode = 0
            proc.__enter__.return_value = proc
            proc.__exit__.return_value = False
            return proc

        with patch.object(bilibili_mod.wbi, 'sign'), \
                patch.object(bilibili_mod.wbi, 'key', 'test_wbi_key'), \
                patch.object(bilibili_mod.client, 'get', new=AsyncMock(return_value=_make_room_resp(live_status=1, room_id=88803, live_start_time=6000))), \
                patch.object(bili_fb, 'update_wbi', new=AsyncMock()), \
                patch.object(bili_fb, 'check_login_status', new=AsyncMock(return_value=1)), \
                patch.object(bili_fb, 'aget_stream', new=AsyncMock(return_value=stream_10000)), \
                patch('biliup.engine.download.SessionLocal', self._TestSession), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=_fake_ff_popen):
            for expected_count, expected_seg in [(1, '00:10:00'), (2, '00:10:00'), (3, '00:10:00'), (4, '01:00:00')]:
                self.assertTrue(await bili_fb.acheck_stream(is_check=False))
                self.assertTrue(bili_fb._prefer_ffmpeg_for_segment_recheck)
                self.assertEqual(bili_fb._transcode_recheck_count, expected_count)
                self.assertTrue(bili_fb.ffmpeg_download())
                self.assertEqual(recorded_to_args[-1], expected_seg)

        for t in bili_fb.segment_processor_thread:
            t.join(timeout=5)

    # 9. Daemon 过期 PID 清理与 ESRCH 兼容
    def test_9_daemon_stale_pid_cleanup_and_esrch_handling(self):
        pidfile = os.path.join(self._tmpdir.name, 'watch_process.pid')
        called = []
        d = daemon_mod.Daemon(pidfile, lambda: None)
        d._daemonize = lambda: called.append('daemonize')
        d._run = lambda: called.append('run')

        # 9a. delpid 忽略 FileNotFoundError
        d.delpid()

        # 9b. 陈旧 PID（进程不存在）自动清理后继续启动
        with open(pidfile, 'w', encoding='utf-8') as f:
            f.write('999999\n')
        with patch.object(daemon_mod.psutil, 'pid_exists', return_value=False):
            d.start()
        self.assertFalse(os.path.exists(pidfile))
        self.assertEqual(called, ['daemonize', 'run'])

        # 9c. 僵尸进程视同陈旧 PID 自动清理
        called.clear()
        with open(pidfile, 'w', encoding='utf-8') as f:
            f.write('55555\n')
        zombie_proc = MagicMock()
        zombie_proc.is_running.return_value = True
        zombie_proc.status.return_value = psutil.STATUS_ZOMBIE
        with patch.object(daemon_mod.psutil, 'pid_exists', return_value=True), \
                patch.object(daemon_mod.psutil, 'Process', return_value=zombie_proc):
            d.start()
        self.assertFalse(os.path.exists(pidfile))
        self.assertEqual(called, ['daemonize', 'run'])

        # 9d. 存活非僵尸 biliup 进程阻止重复启动
        called.clear()
        with open(pidfile, 'w', encoding='utf-8') as f:
            f.write('44444\n')
        live_proc = MagicMock()
        live_proc.is_running.return_value = True
        live_proc.status.return_value = psutil.STATUS_RUNNING
        live_proc.name.return_value = 'biliup'
        live_proc.cmdline.return_value = ['biliup', 'start']
        with patch.object(daemon_mod.psutil, 'pid_exists', return_value=True), \
                patch.object(daemon_mod.psutil, 'Process', return_value=live_proc):
            with self.assertRaises(SystemExit) as sys_exit:
                d.start()
        self.assertEqual(sys_exit.exception.code, 1)
        self.assertTrue(os.path.exists(pidfile))
        self.assertEqual(called, [])

        # 9e. stop() 兼容中文 locale 的 errno.ESRCH 报错并清理 pidfile
        with patch.object(daemon_mod.psutil, 'pid_exists', return_value=True), \
                patch.object(daemon_mod.psutil, 'Process', return_value=live_proc), \
                patch.object(daemon_mod.os, 'getpgid', create=True, return_value=44444), \
                patch.object(
                    daemon_mod.os,
                    'killpg',
                    create=True,
                    side_effect=OSError(errno.ESRCH, '没有那个进程'),
                ):
            d.stop()
        self.assertFalse(os.path.exists(pidfile))

        # 9f. stop() 仅发送一次 SIGTERM，超过 10s 超时后升级 SIGKILL，轮询退出后清理 pidfile
        with open(pidfile, 'w', encoding='utf-8') as f:
            f.write('44445\n')
        mono_values = iter([100.0, 100.5, 111.0, 111.0, 111.0, 111.1, 111.2])
        kill_sigs = []
        probe_calls = [0]

        def _fake_killpg(pgid, sig):
            kill_sigs.append(sig)

        def _fake_os_kill(target_pid, sig):
            probe_calls[0] += 1
            # 前两次在 SIGTERM 等待轮询期间仍存活，升级 SIGKILL 后第 1 次探测存活、第 2 次 ESRCH
            if probe_calls[0] <= 3:
                return None
            raise OSError(errno.ESRCH, 'No such process')

        with patch.object(daemon_mod.signal, 'SIGKILL', 9, create=True), \
                patch.object(daemon_mod.psutil, 'pid_exists', return_value=True), \
                patch.object(daemon_mod.psutil, 'Process', return_value=live_proc), \
                patch.object(daemon_mod.os, 'getpgid', create=True, return_value=44445), \
                patch.object(daemon_mod.os, 'killpg', create=True, side_effect=_fake_killpg), \
                patch.object(daemon_mod.os, 'kill', create=True, side_effect=_fake_os_kill), \
                patch.object(daemon_mod.time, 'monotonic', side_effect=lambda: next(mono_values)), \
                patch.object(daemon_mod.time, 'sleep') as daemon_sleep_mock:
            with self.assertLogs('biliup', level='WARNING') as warn_logs:
                d.stop()

        self.assertFalse(os.path.exists(pidfile))
        self.assertEqual(kill_sigs, [daemon_mod.SIGTERM, 9])
        self.assertEqual(probe_calls[0], 4)
        self.assertIn(call(0.1), daemon_sleep_mock.call_args_list)
        self.assertTrue(any('停止守护进程超时' in msg for msg in warn_logs.output))

        # 9g. 身份校验辅助：python cmdline 包含 biliup、AccessDenied 视为存活
        py_biliup_proc = MagicMock()
        py_biliup_proc.is_running.return_value = True
        py_biliup_proc.status.return_value = psutil.STATUS_RUNNING
        py_biliup_proc.name.return_value = 'python3'
        py_biliup_proc.cmdline.return_value = ['/usr/bin/python3', '-m', 'biliup']
        with patch.object(daemon_mod.psutil, 'pid_exists', return_value=True), \
                patch.object(daemon_mod.psutil, 'Process', return_value=py_biliup_proc):
            self.assertTrue(daemon_mod._is_live_biliup_pid(1234))

        denied_proc = MagicMock()
        denied_proc.is_running.side_effect = psutil.AccessDenied(pid=1234)
        with patch.object(daemon_mod.psutil, 'pid_exists', return_value=True), \
                patch.object(daemon_mod.psutil, 'Process', return_value=denied_proc):
            self.assertTrue(daemon_mod._is_live_biliup_pid(1234))

    # 10. 陈旧 PID 被非 biliup 进程 (sshd) 复用时 start() 清理继续启动，stop() 仅删 PID 且不调用 killpg
    def test_10_daemon_reused_pid_non_biliup_process_safety(self):
        pidfile = os.path.join(self._tmpdir.name, 'watch_reused.pid')
        called = []
        d = daemon_mod.Daemon(pidfile, lambda: None)
        d._daemonize = lambda: called.append('daemonize')
        d._run = lambda: called.append('run')

        sshd_proc = MagicMock()
        sshd_proc.is_running.return_value = True
        sshd_proc.status.return_value = psutil.STATUS_RUNNING
        sshd_proc.name.return_value = 'sshd'
        sshd_proc.cmdline.return_value = ['/usr/sbin/sshd', '-D']

        with open(pidfile, 'w', encoding='utf-8') as f:
            f.write('66666\n')
        with patch.object(daemon_mod.psutil, 'pid_exists', return_value=True), \
                patch.object(daemon_mod.psutil, 'Process', return_value=sshd_proc):
            with self.assertLogs('biliup', level='WARNING') as warn_start:
                d.start()
        self.assertFalse(os.path.exists(pidfile))
        self.assertEqual(called, ['daemonize', 'run'])
        self.assertTrue(any('陈旧或非 biliup 的 PID 文件' in msg for msg in warn_start.output))

        with open(pidfile, 'w', encoding='utf-8') as f:
            f.write('66666\n')
        with patch.object(daemon_mod.psutil, 'pid_exists', return_value=True), \
                patch.object(daemon_mod.psutil, 'Process', return_value=sshd_proc), \
                patch.object(daemon_mod.os, 'killpg', create=True) as mock_killpg, \
                patch.object(daemon_mod.os, 'getpgid', create=True) as mock_getpgid:
            with self.assertLogs('biliup', level='WARNING') as warn_stop:
                d.stop()
        self.assertFalse(os.path.exists(pidfile))
        mock_killpg.assert_not_called()
        mock_getpgid.assert_not_called()
        self.assertTrue(any('陈旧或非 biliup 的 PID 文件' in msg for msg in warn_stop.output))

    # 11. getInfoByRoom HTTP 502/429 与 {"code": 0, "data": None} 可重试恢复，HTTP 404 不重试
    def test_11_bilibili_get_info_http_status_and_null_data_retryability(self):
        stream_ok = {
            10000: {
                'tx': {'url': {'host': 'https://tx.example', 'base_url': '/live_1.flv?', 'extra': 'cdn=tx'}},
            }
        }

        def _make_http_status_error(status_code: int) -> httpx.HTTPStatusError:
            req = httpx.Request('GET', 'https://api.live.bilibili.com/xlive/web-room/v1/index/getInfoByRoom')
            resp = httpx.Response(status_code, request=req)
            return httpx.HTTPStatusError(f'HTTP {status_code}', request=req, response=resp)

        def _make_null_data_resp(payload):
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            resp.json.return_value = payload
            return resp

        # 502 -> 429 -> {"code": 0, "data": None} -> 正常开播 -> 下播退出
        bili = bilibili_mod.Bililive('bili_5xx', 'https://live.bilibili.com/90001')
        responses = [
            _make_http_status_error(502),
            _make_http_status_error(429),
            _make_null_data_resp({'code': 0, 'data': None}),
            _make_room_resp(live_status=1, room_id=90001, live_start_time=7000),
            _make_room_resp(live_status=0, room_id=90001, live_start_time=7000),
        ]
        with patch.object(bilibili_mod.wbi, 'sign'), \
                patch.object(bilibili_mod.wbi, 'key', 'test_wbi_key'), \
                patch.object(bilibili_mod.client, 'get', new=AsyncMock(side_effect=responses)), \
                patch.object(bili, 'update_wbi', new=AsyncMock()), \
                patch.object(bili, 'check_login_status', new=AsyncMock(return_value=1)), \
                patch.object(bili, 'aget_stream', new=AsyncMock(return_value=stream_ok)), \
                patch.object(bili, 'download', return_value=True) as mock_dl, \
                patch.object(bili._stop_event, 'wait', return_value=False) as mock_wait:
            self._run_with_bg_loop(bili.start)

        mock_dl.assert_called_once()
        self.assertEqual(mock_wait.call_args_list, [call(5), call(10), call(15)])
        self.assertFalse(bili._retryable_failure)

        # HTTP 404 不重试、零延迟退出
        bili_404 = bilibili_mod.Bililive('bili_404', 'https://live.bilibili.com/90002')
        with patch.object(bilibili_mod.wbi, 'sign'), \
                patch.object(bilibili_mod.wbi, 'key', 'test_wbi_key'), \
                patch.object(bilibili_mod.client, 'get', new=AsyncMock(side_effect=_make_http_status_error(404))), \
                patch.object(bili_404, 'update_wbi', new=AsyncMock()), \
                patch.object(bili_404._stop_event, 'wait', return_value=False) as mock_wait_404:
            self._run_with_bg_loop(bili_404.start)

        self.assertFalse(bili_404._retryable_failure)
        mock_wait_404.assert_not_called()

    # 12. 冷启动 wbi.key is None 且首轮 update_wbi() 失败时不抛 ValueError 并可重试恢复
    def test_12_wbi_cold_start_none_key_no_valueerror_and_recovers(self):
        bilibili_mod.wbi.key = None
        bilibili_mod.wbi.last_update = 0

        stream_ok = {
            10000: {
                'tx': {'url': {'host': 'https://tx.example', 'base_url': '/live_wbi.flv?', 'extra': 'cdn=tx'}},
            }
        }
        img_part = '7cd084941338484aae1ad9425b84077c'
        sub_part = '4932caff0ff746eab6f01bf08b70ac45'
        user_status_results = [
            {},  # 第 1 轮冷启动 nav 失败，wbi.key 仍为 None
            {    # 第 2 轮恢复拿到 wbi_img，第 2 轮后续 check_login_status 再调一次
                'isLogin': True,
                'uname': 'tester',
                'mid': 123,
                'wbi_img': {
                    'img_url': f'https://i0.hdslb.com/bfs/wbi/{img_part}.png',
                    'sub_url': f'https://i0.hdslb.com/bfs/wbi/{sub_part}.png',
                },
            },
            {'isLogin': True, 'uname': 'tester', 'mid': 123},
        ]
        room_resps = [
            _make_room_resp(live_status=1, room_id=90003, live_start_time=8000),
            _make_room_resp(live_status=0, room_id=90003, live_start_time=8000),
        ]

        bili = bilibili_mod.Bililive('bili_wbi', 'https://live.bilibili.com/90003')
        with patch.object(bili, 'get_user_status', new=AsyncMock(side_effect=user_status_results)), \
                patch.object(bilibili_mod.client, 'get', new=AsyncMock(side_effect=room_resps)) as room_get_mock, \
                patch.object(bili, 'aget_stream', new=AsyncMock(return_value=stream_ok)), \
                patch.object(bili, 'download', return_value=True) as mock_dl, \
                patch.object(bili._stop_event, 'wait', return_value=False) as mock_wait:
            with self.assertLogs('biliup', level='WARNING') as wbi_warns:
                self._run_with_bg_loop(bili.start)

        mock_dl.assert_called_once()
        self.assertEqual(mock_wait.call_args_list, [call(5)])
        self.assertEqual(room_get_mock.await_count, 2)
        self.assertIsNotNone(bilibili_mod.wbi.key)
        self.assertTrue(any('WBI key' in msg for msg in wbi_warns.output))

    # 13. ffmpeg_download 重命名失败 (PermissionError) 时不触发 danmaku.save() 并兜底写入 FileList
    def test_13_ffmpeg_download_rename_permission_error_safe_callback_and_fallback_db(self):
        class DummyFFmpegDL(download_mod.DownloadBase):
            async def acheck_stream(self, is_check=False):
                return True

        # download_file_rename 通过 _rename_with_retry 重试，成功返回 True / 耗尽返回 False
        src_retry = 'retry_src.flv.part'
        dst_retry = 'retry_dst.flv'
        with open(src_retry, 'wb') as f:
            f.write(b'DATA')
        rename_attempts = [0]
        orig_os_rename = download_mod.os.rename

        def _flaky_rename(src, dst):
            rename_attempts[0] += 1
            if rename_attempts[0] == 1:
                raise PermissionError(errno.EACCES, 'locked once')
            orig_os_rename(src, dst)

        with patch('biliup.engine.download.os.rename', side_effect=_flaky_rename), \
                patch('biliup.engine.download.time.sleep'):
            self.assertTrue(download_mod.DownloadBase.download_file_rename(src_retry, dst_retry))
        self.assertEqual(rename_attempts[0], 2)
        self.assertTrue(os.path.isfile(dst_retry))

        def _make_popen_with_part(returncode: int, payload: bytes):
            def _popen(cmd, **kwargs):
                part_path = cmd[-1]
                with open(part_path, 'wb') as f:
                    f.write(payload)
                proc = MagicMock()
                proc.stdout.readline.return_value = b''
                proc.returncode = returncode
                proc.__enter__.return_value = proc
                proc.__exit__.return_value = False
                return proc
            return _popen

        # 13a. returncode=1，final_path 不存在，_rename_with_retry 抛 PermissionError
        dl_no_dst = DummyFFmpegDL('perm_up1', 'https://live.bilibili.com/90010', suffix='flv')
        dl_no_dst.raw_stream_url = 'https://cdn.example/live.flv'
        dl_no_dst.filename_prefix = 'perm_no_dst'
        dl_no_dst.danmaku = MagicMock()
        with self._TestSession() as db:
            dl_no_dst.database_row_id = add_stream_info(db, dl_no_dst.fname, dl_no_dst.url, time.localtime())

        with patch('biliup.engine.download.SessionLocal', self._TestSession), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=_make_popen_with_part(1, b'PART1' * 256)), \
                patch('biliup.engine.download._rename_with_retry', side_effect=PermissionError('win lock')):
            ret1 = dl_no_dst.ffmpeg_download()

        self.assertFalse(ret1)
        self.assertTrue(os.path.isfile('perm_no_dst.flv.part'))
        self.assertFalse(os.path.exists('perm_no_dst.flv'))
        dl_no_dst.danmaku.save.assert_not_called()
        with self._TestSession() as db:
            self.assertEqual(get_file_list(db, dl_no_dst.database_row_id), ['perm_no_dst.flv'])

        # 13b. returncode=1，final_path 已存在（例如同秒重名旧文件），_rename_with_retry 抛 PermissionError 时不得误调回调覆盖旧文件弹幕
        with open('perm_has_dst.flv', 'wb') as f:
            f.write(b'EXISTING_OLD_FLV')
        dl_has_dst = DummyFFmpegDL('perm_up2', 'https://live.bilibili.com/90011', suffix='flv')
        dl_has_dst.raw_stream_url = 'https://cdn.example/live.flv'
        dl_has_dst.danmaku = MagicMock()
        with self._TestSession() as db:
            dl_has_dst.database_row_id = add_stream_info(db, dl_has_dst.fname, dl_has_dst.url, time.localtime())

        with patch('biliup.engine.download.SessionLocal', self._TestSession), \
                patch.object(dl_has_dst, 'gen_download_filename', return_value='perm_has_dst'), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=_make_popen_with_part(1, b'PART2' * 256)), \
                patch('biliup.engine.download._rename_with_retry', side_effect=PermissionError('target locked')):
            ret2 = dl_has_dst.ffmpeg_download()

        self.assertFalse(ret2)
        self.assertTrue(os.path.isfile('perm_has_dst.flv.part'))
        dl_has_dst.danmaku.save.assert_not_called()
        with self._TestSession() as db:
            self.assertEqual(get_file_list(db, dl_has_dst.database_row_id), ['perm_has_dst.flv'])

        # 13c. returncode=0 时若重命名失败同样不调用 danmaku.save() 并兜底写入 FileList
        dl_rc0 = DummyFFmpegDL('perm_up3', 'https://live.bilibili.com/90012', suffix='flv')
        dl_rc0.raw_stream_url = 'https://cdn.example/live.flv'
        dl_rc0.filename_prefix = 'perm_rc0'
        dl_rc0.danmaku = MagicMock()
        with self._TestSession() as db:
            dl_rc0.database_row_id = add_stream_info(db, dl_rc0.fname, dl_rc0.url, time.localtime())

        with patch('biliup.engine.download.SessionLocal', self._TestSession), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=_make_popen_with_part(0, b'PART0')), \
                patch('biliup.engine.download._rename_with_retry', side_effect=PermissionError('locked rc0')):
            ret3 = dl_rc0.ffmpeg_download()

        self.assertTrue(ret3)
        dl_rc0.danmaku.save.assert_not_called()
        with self._TestSession() as db:
            self.assertEqual(get_file_list(db, dl_rc0.database_row_id), ['perm_rc0.flv'])

    # 14. recheck_max=0 禁用短切片与 5 分钟短重检分段不误升级惩罚等级
    async def test_14_recheck_max_zero_and_short_recheck_heal_window_sync(self):
        stream_10000 = {
            10000: {'tx': {'url': {'host': 'https://tx.cdn', 'base_url': '/10000.flv?', 'extra': 'cdn=tx'}}}
        }
        stream_250 = {
            250: {'tx': {'url': {'host': 'https://tx.cdn', 'base_url': '/250.flv?', 'extra': 'cdn=tx'}}}
        }

        def _fake_ff_popen(cmd, **kwargs):
            to_arg = cmd[cmd.index('-to') + 1] if '-to' in cmd else None
            recorded_to.append(to_arg)
            proc = MagicMock()
            proc.stdout.readline.return_value = b''
            proc.returncode = 0
            proc.__enter__.return_value = proc
            proc.__exit__.return_value = False
            return proc

        # 14a. bili_transcode_recheck_max_segments=0 时保持原始 segment_time
        recorded_to = []
        config['bili_transcode_recheck_max_segments'] = 0
        config['bili_transcode_recheck_segment_time'] = '00:05:00'
        bili_zero_max = bilibili_mod.Bililive('bili_rm0', 'https://live.bilibili.com/90020')
        bili_zero_max.downloader = 'mesio'
        bili_zero_max.bili_qn = 250
        bili_zero_max.bili_transcode_fallback_ffmpeg = True
        bili_zero_max.segment_time = '01:00:00'

        with patch.object(bilibili_mod.wbi, 'sign'), \
                patch.object(bilibili_mod.wbi, 'key', 'test_wbi_key'), \
                patch.object(bilibili_mod.client, 'get', new=AsyncMock(return_value=_make_room_resp(live_status=1, room_id=90020, live_start_time=9000))), \
                patch.object(bili_zero_max, 'update_wbi', new=AsyncMock()), \
                patch.object(bili_zero_max, 'check_login_status', new=AsyncMock(return_value=1)), \
                patch.object(bili_zero_max, 'aget_stream', new=AsyncMock(return_value=stream_10000)), \
                patch('biliup.engine.download.SessionLocal', self._TestSession), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=_fake_ff_popen):
            self.assertTrue(await bili_zero_max.acheck_stream(is_check=False))
            self.assertTrue(bili_zero_max._prefer_ffmpeg_for_segment_recheck)
            self.assertTrue(bili_zero_max.ffmpeg_download())

        self.assertEqual(recorded_to, ['01:00:00'])
        self.assertEqual(bili_zero_max._last_effective_segment_sec, 3600)

        # 14b. bili_transcode_recheck_segment_time='00:05:00' 录满 300s 进入下轮 acheck_stream 时，level 保持 0
        bilibili_mod._BILIUP_PENALTY_STATE.clear()
        recorded_to.clear()
        config['bili_transcode_recheck_max_segments'] = 3
        config['bili_transcode_recheck_segment_time'] = '00:05:00'

        bili_sync = bilibili_mod.Bililive('bili_sync_win', 'https://live.bilibili.com/90021')
        bili_sync.downloader = 'mesio'
        bili_sync.bili_qn = 250
        bili_sync.bili_transcode_fallback_ffmpeg = True
        bili_sync.segment_time = '01:00:00'
        with self._TestSession() as db:
            bili_sync.database_row_id = add_stream_info(db, bili_sync.fname, bili_sync.url, time.localtime())

        now_clock = [10000.0]

        def _fake_time():
            return now_clock[0]

        with patch.object(bilibili_mod.wbi, 'sign'), \
                patch.object(bilibili_mod.wbi, 'key', 'test_wbi_key'), \
                patch.object(bilibili_mod.time, 'time', side_effect=_fake_time), \
                patch.object(bilibili_mod.client, 'get', new=AsyncMock(return_value=_make_room_resp(live_status=1, room_id=90021, live_start_time=9100))), \
                patch.object(bili_sync, 'update_wbi', new=AsyncMock()), \
                patch.object(bili_sync, 'check_login_status', new=AsyncMock(return_value=1)), \
                patch.object(bili_sync, 'aget_stream', new=AsyncMock(side_effect=[stream_10000, stream_250])), \
                patch('biliup.engine.download.shutil.which', return_value='/usr/bin/ffmpeg'), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=_fake_ff_popen), \
                patch.object(bili_sync, 'mesio_download', return_value=True) as mock_mesio, \
                patch('biliup.engine.download._resolve_mesio_binary', return_value='/usr/bin/mesio'):
            # Round 1 via DownloadBase.run(): 仅原画 -> 回退 ffmpeg 5 分钟分段 -> 记录 _last_effective_segment_sec=300
            self.assertTrue(self._run_with_bg_loop(bili_sync.run))
            self.assertEqual(recorded_to, ['00:05:00'])
            self.assertEqual(bili_sync._last_effective_segment_sec, 300)
            self.assertEqual(bilibili_mod._BILIUP_PENALTY_STATE['90021']['level'], 0)

            # 模拟录满 300s 正常切段进入第 2 轮 run()
            now_clock[0] = 10300.0
            self.assertTrue(self._run_with_bg_loop(bili_sync.run))

        self.assertEqual(bilibili_mod._BILIUP_PENALTY_STATE['90021']['level'], 0)
        self.assertEqual(bilibili_mod._BILIUP_PENALTY_STATE['90021']['last_time'], 10300.0)
        mock_mesio.assert_called_once_with('/usr/bin/mesio')
        # 第 2 轮已走非 ffmpeg 路径 (mesio)，_last_effective_segment_sec 已重置为 None
        self.assertIsNone(bili_sync._last_effective_segment_sec)

        for t in bili_zero_max.segment_processor_thread + bili_sync.segment_processor_thread:
            t.join(timeout=5)

    # 15. PR Review 修复回归覆盖（Daemon 参数精准校验/SIGKILL存活保留PID/AccessDenied拒绝killpg、HTTP重定向防重放、Danmaku保存写入后回调与超时停止、bilibili b23/missing_live_status/hls_ts/malformed_codec/unnamed_cdn、纯秒数与time_range分段窗口同步）
    async def test_15_pr_review_hardening_fixes(self):
        # 15a. Daemon 精准进程身份校验 + AccessDenied 停机拒绝 killpg + SIGKILL 超时保留 PID
        pidfile = os.path.join(self._tmpdir.name, 'watch_hardened.pid')
        d = daemon_mod.Daemon(pidfile, lambda: None)
        d._daemonize = lambda: None
        d._run = lambda: None

        tail_proc = MagicMock()
        tail_proc.is_running.return_value = True
        tail_proc.status.return_value = psutil.STATUS_RUNNING
        tail_proc.name.return_value = 'tail'
        tail_proc.cmdline.return_value = ['tail', '-f', '/tmp/biliup.log']

        worker_proc = MagicMock()
        worker_proc.is_running.return_value = True
        worker_proc.status.return_value = psutil.STATUS_RUNNING
        worker_proc.name.return_value = 'python3'
        worker_proc.cmdline.return_value = ['/usr/bin/python3', 'worker.py', '--label', 'biliup-backup']

        inline_c_proc = MagicMock()
        inline_c_proc.is_running.return_value = True
        inline_c_proc.status.return_value = psutil.STATUS_RUNNING
        inline_c_proc.name.return_value = 'python3'
        inline_c_proc.cmdline.return_value = ['python3', '-c', 'import time; time.sleep(300) # /tmp/biliup/__main__.py']

        for fake_proc in (tail_proc, worker_proc, inline_c_proc):
            with patch.object(daemon_mod.psutil, 'pid_exists', return_value=True), \
                    patch.object(daemon_mod.psutil, 'Process', return_value=fake_proc):
                self.assertFalse(daemon_mod._is_live_biliup_pid(22222))

        denied_proc = MagicMock()
        denied_proc.is_running.side_effect = psutil.AccessDenied(pid=33333)
        with open(pidfile, 'w', encoding='utf-8') as f:
            f.write('33333\n')
        with patch.object(daemon_mod.psutil, 'pid_exists', return_value=True), \
                patch.object(daemon_mod.psutil, 'Process', return_value=denied_proc), \
                patch.object(daemon_mod.os, 'killpg', create=True) as mock_killpg:
            with self.assertRaises(SystemExit) as cm_ad:
                d.stop()
        self.assertEqual(cm_ad.exception.code, 1)
        self.assertTrue(os.path.exists(pidfile))
        mock_killpg.assert_not_called()

        # SIGKILL 后 2 秒进程仍存活时保留 pidfile 并退出非 0
        stuck_proc = MagicMock()
        stuck_proc.is_running.return_value = True
        stuck_proc.status.return_value = psutil.STATUS_RUNNING
        stuck_proc.name.return_value = 'biliup'
        stuck_proc.cmdline.return_value = ['biliup', 'start']
        mono_stuck = iter([100.0, 111.0, 111.0, 111.5, 113.5])
        with patch.object(daemon_mod.signal, 'SIGKILL', 9, create=True), \
                patch.object(daemon_mod.psutil, 'pid_exists', return_value=True), \
                patch.object(daemon_mod.psutil, 'Process', return_value=stuck_proc), \
                patch.object(daemon_mod.os, 'getpgid', create=True, return_value=33333), \
                patch.object(daemon_mod.os, 'killpg', create=True), \
                patch.object(daemon_mod.os, 'kill', create=True, return_value=None), \
                patch.object(daemon_mod.time, 'monotonic', side_effect=lambda: next(mono_stuck)), \
                patch.object(daemon_mod.time, 'sleep'):
            with self.assertRaises(SystemExit) as cm_stuck:
                d.stop()
        self.assertEqual(cm_stuck.exception.code, 1)
        self.assertTrue(os.path.exists(pidfile))

        # 15b. _RetryingAsyncClient: POST 初始连接失败可重试，但 307/308 重定向目标连接失败不重放 POST
        c = util_mod._RetryingAsyncClient(follow_redirects=True)
        try:
            post_req = c.build_request('POST', 'https://api.example.com/v1/query')
            ok_post_resp = httpx.Response(200, request=post_req, text='ok')
            with patch.object(
                httpx.AsyncClient,
                'send',
                new=AsyncMock(side_effect=[httpx.ConnectTimeout('hop1 down', request=post_req), ok_post_resp]),
            ) as super_send_init, \
                    patch.object(util_mod.asyncio, 'sleep', new=AsyncMock()):
                with self.assertLogs('biliup', level='WARNING') as retry_logs:
                    res = await c.send(post_req)
            self.assertEqual(res.status_code, 200)
            self.assertEqual(super_send_init.await_count, 2)
            self.assertTrue(any('HTTP 建连失败' in msg for msg in retry_logs.output))

            redir_target_req = c.build_request('POST', 'https://target.example.com/v1/query')
            with patch.object(
                httpx.AsyncClient,
                'send',
                new=AsyncMock(side_effect=httpx.ConnectError('hop2 down', request=redir_target_req)),
            ) as super_send_redir, \
                    patch.object(util_mod.asyncio, 'sleep', new=AsyncMock()) as sleep_redir:
                with self.assertRaises(httpx.ConnectError):
                    await c.send(post_req)
            self.assertEqual(super_send_redir.await_count, 1)
            sleep_redir.assert_not_awaited()
        finally:
            await c.aclose()

        # 15c. DanmakuClient: stop() 在初始化滞后期间被调用时，滞后启动的 __run 直接退出不再建连；save() 回调前确保 XML 落盘
        dm_delayed = danmaku_mod.DanmakuClient('https://live.bilibili.com/12345', 'dm_delayed', {'room_id': 12345})
        dm_delayed.stop()
        with patch.object(danmaku_mod.Bilibili, 'get_ws_info', new=AsyncMock()) as ws_mock:
            await dm_delayed._DanmakuClient__run(threading.Event())
        ws_mock.assert_not_awaited()

        dm_flush = danmaku_mod.DanmakuClient('https://live.bilibili.com/12345', 'dm_flush_base', {'room_id': 12345})
        dm_flush._DanmakuClient__dm_queue = asyncio.Queue()
        flush_task = asyncio.create_task(dm_flush._DanmakuClient__print_danmaku())
        done_ev = asyncio.Event()
        await dm_flush._DanmakuClient__dm_queue.put({
            'msg_type': 'danmaku',
            'content': 'after_save_interval_msg',
            'uid': 1,
            'color': '16777215',
        })
        await dm_flush._DanmakuClient__dm_queue.put({
            'msg_type': 'save',
            'file_name': 'flushed_segment.xml',
            'callback': lambda: done_ev.set(),
        })
        await asyncio.wait_for(done_ev.wait(), timeout=2.0)
        self.assertTrue(os.path.isfile('flushed_segment.xml'))
        with open('flushed_segment.xml', 'r', encoding='utf-8') as xml_f:
            self.assertIn('after_save_interval_msg', xml_f.read())
        flush_task.cancel()
        await asyncio.wait([flush_task])

        # 15d. Bililive: b23.tv 瞬态错误可重试、room_info 缺 live_status 不误判下播、hls_ts 路由、畸形后续 codec 与匿名多 codec CDN 合并
        bili_b23 = bilibili_mod.Bililive('bili_b23', 'https://b23.tv/abc123')
        with patch.object(bilibili_mod.client, 'get', new=AsyncMock(side_effect=httpx.ConnectTimeout('b23 timeout'))):
            self.assertFalse(await bili_b23.acheck_stream(is_check=False))
        self.assertTrue(bili_b23._retryable_failure)

        bili_bad_b23 = bilibili_mod.Bililive('bili_bad_b23', 'https://b23.tv/bad')
        bad_redir = MagicMock()
        bad_redir.status_code = 302
        bad_redir.next_request = SimpleNamespace(url='https://www.example.com/not_live')
        with patch.object(bilibili_mod.client, 'get', new=AsyncMock(return_value=bad_redir)):
            self.assertFalse(await bili_bad_b23.acheck_stream(is_check=False))
        self.assertFalse(bili_bad_b23._retryable_failure)

        bili_missing_ls = bilibili_mod.Bililive('bili_missing_ls', 'https://live.bilibili.com/90030')
        bili_missing_ls.raw_stream_url = 'https://keep.example/old.m3u8'
        missing_ls_resp = MagicMock()
        missing_ls_resp.raise_for_status = MagicMock()
        missing_ls_resp.json.return_value = {'code': 0, 'data': {'room_info': {'room_id': 90030}}}
        with patch.object(bilibili_mod.wbi, 'sign'), \
                patch.object(bilibili_mod.wbi, 'key', 'test_wbi_key'), \
                patch.object(bilibili_mod.client, 'get', new=AsyncMock(return_value=missing_ls_resp)), \
                patch.object(bili_missing_ls, 'update_wbi', new=AsyncMock()):
            self.assertFalse(await bili_missing_ls.acheck_stream(is_check=False))
        self.assertTrue(bili_missing_ls._retryable_failure)
        self.assertEqual(bili_missing_ls.raw_stream_url, 'https://keep.example/old.m3u8')

        bili_edge = bilibili_mod.Bililive('bili_edge', 'https://live.bilibili.com/90031')
        bili_edge._Bililive__real_room_id = 90031
        mixed_codecs_play_info = {
            'playurl_info': {
                'playurl': {
                    'stream': [
                        {
                            'protocol_name': 'http_hls',
                            'format': [
                                {
                                    'format_name': 'ts',
                                    'codec': [
                                        {
                                            'current_qn': 10000,
                                            'base_url': '/hls_ts.m3u8?',
                                            'url_info': [{'host': 'https://hlsts.cdn', 'extra': 'cdn=tx'}],
                                        }
                                    ],
                                }
                            ],
                        },
                        {
                            'protocol_name': 'http_stream',
                            'format': [
                                {
                                    'format_name': 'flv',
                                    'codec': [
                                        {
                                            'current_qn': 10000,
                                            'base_url': '/flv.flv?',
                                            'url_info': [{'host': 'https://anon1.cdn', 'extra': 'foo=1'}],
                                        },
                                        {
                                            'current_qn': 10000,
                                            'base_url': '/flv2.flv?',
                                            'url_info': [
                                                {'host': 'https://anon2.cdn', 'extra': 'bar=2'},
                                                {},
                                            ],
                                        },
                                    ],
                                }
                            ],
                        },
                    ]
                }
            }
        }
        with patch.object(bili_edge, 'get_play_info', new=AsyncMock(return_value=mixed_codecs_play_info)):
            hls_ts_streams = await bili_edge.aget_stream(10000, 'hls_ts', 0)
            flv_streams = await bili_edge.aget_stream(10000, 'stream', 0)
        self.assertEqual(hls_ts_streams[10000]['tx']['url']['base_url'], '/hls_ts.m3u8?')
        self.assertEqual(len(flv_streams[10000]), 2)
        self.assertEqual(
            {info['url']['host'] for info in flv_streams[10000].values()},
            {'https://anon1.cdn', 'https://anon2.cdn'},
        )

        # 15e. ffmpeg_download: 纯秒数 segment_time='120' 不被拉长，且基于 get_duration 结果记录 _last_effective_segment_sec
        config['bili_transcode_recheck_max_segments'] = 3
        config['bili_transcode_recheck_segment_time'] = '00:10:00'
        recorded_plain_to = []

        def _fake_plain_popen(cmd, **kwargs):
            recorded_plain_to.append(cmd[cmd.index('-to') + 1] if '-to' in cmd else None)
            proc = MagicMock()
            proc.stdout.readline.return_value = b''
            proc.returncode = 0
            proc.__enter__.return_value = proc
            proc.__exit__.return_value = False
            return proc

        bili_plain = bilibili_mod.Bililive('bili_plain_sec', 'https://live.bilibili.com/90032')
        bili_plain.raw_stream_url = 'https://tx.cdn/live.flv'
        bili_plain._prefer_ffmpeg_for_segment_recheck = True
        bili_plain._transcode_recheck_count = 1
        bili_plain.segment_time = '120'
        with patch('biliup.engine.download.SessionLocal', self._TestSession), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=_fake_plain_popen):
            self.assertTrue(bili_plain.ffmpeg_download())
        self.assertEqual(recorded_plain_to, ['120'])
        self.assertEqual(bili_plain._last_effective_segment_sec, 120)

        bili_tr = bilibili_mod.Bililive('bili_tr_limit', 'https://live.bilibili.com/90033')
        bili_tr.raw_stream_url = 'https://tx.cdn/live.flv'
        bili_tr._prefer_ffmpeg_for_segment_recheck = True
        bili_tr._transcode_recheck_count = 1
        bili_tr.segment_time = '01:00:00'
        config['bili_transcode_recheck_segment_time'] = '00:05:00'
        with patch('biliup.engine.download.SessionLocal', self._TestSession), \
                patch('biliup.engine.download.get_duration', return_value='00:02:00'), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=_fake_plain_popen):
            self.assertTrue(bili_tr.ffmpeg_download())
        self.assertEqual(recorded_plain_to[-1], '00:02:00')
        self.assertEqual(bili_tr._last_effective_segment_sec, 120)

        # 数值型 recheck 配置 (int 300) 转成 str 传给 Popen，且纯秒数搭配 time_range 时仍受缩短上限约束
        config['bili_transcode_recheck_segment_time'] = 300
        bili_num = bilibili_mod.Bililive('bili_num_sec', 'https://live.bilibili.com/90034')
        bili_num.raw_stream_url = 'https://tx.cdn/live.flv'
        bili_num._prefer_ffmpeg_for_segment_recheck = True
        bili_num._transcode_recheck_count = 1
        bili_num.segment_time = '01:00:00'
        now_utc = download_mod.datetime.now(download_mod.timezone.utc)
        from datetime import timedelta
        bili_num.time_range = json.dumps([
            (now_utc - timedelta(minutes=10)).isoformat(),
            (now_utc + timedelta(minutes=30)).isoformat(),
        ])
        with patch('biliup.engine.download.SessionLocal', self._TestSession), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=_fake_plain_popen):
            self.assertTrue(bili_num.ffmpeg_download())
        self.assertIsInstance(recorded_plain_to[-1], str)
        self.assertEqual(recorded_plain_to[-1], '00:05:00')
        self.assertEqual(bili_num._last_effective_segment_sec, 300)

        # 字符串纯秒数 '120' 搭配宽裕 time_range 时保持 '120' 不被拉长到 time_range 剩余秒数，且 mesio_download 正确传递 -d 120s
        tr_wide = json.dumps([
            (now_utc - timedelta(minutes=10)).isoformat(),
            (now_utc + timedelta(minutes=30)).isoformat(),
        ])
        self.assertEqual(download_mod.get_duration('120', tr_wide), '120')

        mesio_cmds = []

        def _fake_mesio_popen(cmd, **kwargs):
            mesio_cmds.append(list(cmd))
            proc = MagicMock()
            proc.pid = 77777
            proc.stdout.readline.return_value = b''
            proc.poll.return_value = 0
            proc.returncode = 0
            proc.wait.return_value = 0
            return proc

        mesio_plain = bilibili_mod.Bililive('mesio_plain_sec', 'https://live.bilibili.com/90035')
        mesio_plain.raw_stream_url = 'https://tx.cdn/live.flv'
        mesio_plain.segment_time = '120'
        mesio_plain.time_range = tr_wide
        with patch('biliup.engine.download.subprocess.Popen', side_effect=_fake_mesio_popen):
            mesio_plain.mesio_download('/usr/bin/mesio')
        self.assertEqual(len(mesio_cmds), 1)
        self.assertIn('-d', mesio_cmds[0])
        self.assertEqual(mesio_cmds[0][mesio_cmds[0].index('-d') + 1], '120s')


if __name__ == '__main__':
    unittest.main()
