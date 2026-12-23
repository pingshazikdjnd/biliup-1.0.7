import asyncio
import copy
import io
import json
import os
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import MagicMock, patch

import aiohttp
import requests

from biliup.config import config
from biliup.engine.upload import UploadBase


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
        import biliup.uploader as uploader_mod
        import biliup.plugins.biliuprs as biliuprs_mod
        import biliup.plugins.stream_gears as sg_mod
        import biliup.plugins.bili_webup as webup_mod
        return app_mod, uploader_mod, biliuprs_mod, sg_mod, webup_mod
    finally:
        asyncio.get_running_loop = orig_get_running_loop
        temp_loop.close()


app_mod, uploader_mod, biliuprs_mod, sg_mod, webup_mod = _bootstrap_biliup()


class TestPR6UploadContracts(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._config_snapshot = {
            k: (v if k == 'PluginInfo' else copy.deepcopy(v))
            for k, v in config.data.items()
        }
        self._upload_filename_snapshot = list(app_mod.context.get('upload_filename', []))
        self._tmpdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self._tmpdir.cleanup()
        app_mod.context['upload_filename'] = self._upload_filename_snapshot
        config.data.clear()
        config.data.update(self._config_snapshot)

    def _base_data(self):
        return {
            'name': 'streamer_a',
            'format_title': 'My Stream Title',
            'url': 'https://live.test/room',
        }

    def test_interaction_flags_propagated_across_plugins(self):
        file_item = UploadBase.FileInfo(video='demo.flv', danmaku=None)

        # 1. biliuprs -> upload_args + stream_gears_upload -> stream_gears.upload(bool)
        captured_process_kwargs = {}

        class FakeConn:
            def __init__(self):
                self.closed = False

            def poll(self):
                return False

            def close(self):
                self.closed = True

        class FakeProcess:
            def __init__(self, target=None, daemon=None, kwargs=None):
                captured_process_kwargs['target'] = target
                captured_process_kwargs['kwargs'] = dict(kwargs or {})
                self.exitcode = 0

            def start(self):
                pass

            def join(self):
                pass

        fake_ctx = types.SimpleNamespace(Process=FakeProcess)
        parent_conn, child_conn = FakeConn(), FakeConn()

        up_rs = biliuprs_mod.BiliWeb(
            'streamer_a',
            self._base_data(),
            dtime=3600,
            up_close_reply=1,
            up_selection_reply=0,
            up_close_danmu=1,
        )
        with patch.object(biliuprs_mod.mp, 'Pipe', return_value=(parent_conn, child_conn)), \
             patch.object(biliuprs_mod.mp, 'get_context', return_value=fake_ctx):
            res = up_rs.upload([file_item])

        self.assertEqual(res, [file_item])
        self.assertTrue(parent_conn.closed)
        self.assertTrue(child_conn.closed)
        upload_kwargs = captured_process_kwargs['kwargs']
        self.assertIs(upload_kwargs['up_close_reply'], True)
        self.assertIs(upload_kwargs['up_selection_reply'], False)
        self.assertIs(upload_kwargs['up_close_danmu'], True)
        self.assertIsNotNone(upload_kwargs['dtime'])

        sg_calls = []
        with patch.object(biliuprs_mod.stream_gears, 'upload', side_effect=lambda *a, **kw: sg_calls.append(kw)):
            biliuprs_mod.stream_gears_upload(
                upload_kwargs['ex_conn'],
                upload_kwargs['lines'],
                **{k: v for k, v in upload_kwargs.items() if k not in ('ex_conn', 'lines')},
            )
        self.assertIs(sg_calls[0]['up_close_reply'], True)
        self.assertIs(sg_calls[0]['up_selection_reply'], False)
        self.assertIs(sg_calls[0]['up_close_danmu'], True)

        # 2. stream_gears plugin 兼容 str 列表与 FileInfo 列表并透传 bool 互动字段
        sg_plugin = sg_mod.BiliWeb(
            'streamer_a',
            self._base_data(),
            up_close_reply=1,
            up_selection_reply=1,
            up_close_danmu=0,
        )
        sg_calls.clear()
        with patch.object(sg_mod.stream_gears, 'upload', side_effect=lambda *a, **kw: sg_calls.append(kw)):
            sg_plugin.upload(['manual_clip.mp4'])
            sg_plugin.upload([file_item])
        self.assertEqual(sg_calls[0]['video_path'], ['manual_clip.mp4'])
        self.assertEqual(sg_calls[1]['video_path'], ['demo.flv'])
        self.assertIs(sg_calls[0]['up_close_reply'], True)
        self.assertIs(sg_calls[0]['up_selection_reply'], True)
        self.assertIs(sg_calls[0]['up_close_danmu'], False)

        # 3. bili_webup.BiliWeb user 可选且透传互动字段至 Data
        captured_videos = []

        class FakeWebBili:
            def __init__(self, video):
                captured_videos.append(video)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def login(self, *args):
                pass

            def upload_file(self, filepath, lines, threads):
                return {'title': 'clip', 'filename': 'fn'}

            def submit(self, submit_api):
                return {'code': 0, 'data': {'aid': 1}}

        web_plugin = webup_mod.BiliWeb(
            'streamer_a',
            self._base_data(),
            up_close_reply=1,
            up_selection_reply=0,
            up_close_danmu=1,
        )
        self.assertEqual(web_plugin.user, {})
        with patch.object(webup_mod, 'BiliBili', FakeWebBili):
            web_plugin.upload([file_item])
        self.assertIs(captured_videos[0].up_close_reply, True)
        self.assertIs(captured_videos[0].up_selection_reply, False)
        self.assertIs(captured_videos[0].up_close_danmu, True)

    def test_biliuprs_season_matches_exact_aid_from_stream_gears_result(self):
        cookie_path = os.path.join(self._tmpdir.name, 'cookie.json')
        with open(cookie_path, 'w', encoding='utf-8') as f:
            json.dump({'cookie_info': {'cookies': [{'name': 'bili_jct', 'value': 'csrf_1'}]}}, f)

        # 同名稿件存在多个，但必须精确命中 stream_gears.upload 返回的 aid=1003
        archives_payload = {
            'code': 0,
            'data': {
                'arc_audits': [
                    {
                        'Archive': {'aid': 1002, 'title': 'My Stream Title'},
                        'cid_list': [2002],
                        'Videos': [],
                    },
                    {
                        'Archive': {'aid': 1003, 'title': 'My Stream Title'},
                        'cid_list': [2003],
                        'Videos': [],
                    },
                ]
            },
        }

        added_seasons = []

        class FakeSession:
            def __init__(self):
                self.cookies = requests.cookies.RequestsCookieJar()
                self.headers = {}

            def get(self, url, params=None, timeout=None):
                return types.SimpleNamespace(json=lambda: archives_payload)

            def close(self):
                pass

        class FakeSeasonBili(webup_mod.BiliBili):
            def __init__(self, video):
                super().__init__(video)
                self._BiliBili__session = FakeSession()
                self._BiliBili__bili_jct = None

            def add_to_season(self, section_id, episodes):
                added_seasons.append((section_id, episodes, self._BiliBili__bili_jct))
                return {'code': 0}

        class FakeConn:
            def __init__(self, shared_messages):
                self._messages = shared_messages

            def send(self, msg):
                self._messages.append(msg)

            def poll(self):
                return len(self._messages) > 0

            def recv(self):
                return self._messages.pop(0)

            def close(self):
                pass

        class FakeProcess:
            def __init__(self, target=None, args=(), kwargs=None, **extra):
                self._target = target
                self._args = args
                self._kwargs = kwargs or {}
                self.exitcode = 0

            def start(self):
                self._target(*self._args, **self._kwargs)

            def join(self):
                pass

        pipe_buffer = []
        parent_conn = FakeConn(pipe_buffer)
        child_conn = FakeConn(pipe_buffer)

        up = biliuprs_mod.BiliWeb(
            'streamer_a',
            self._base_data(),
            dtime=7200,
            user_cookie=cookie_path,
            section_id=5566,
        )
        file_item = UploadBase.FileInfo(video='demo.flv', danmaku=None)
        with patch.object(biliuprs_mod.mp, 'Pipe', return_value=(parent_conn, child_conn)), \
             patch.object(biliuprs_mod.mp, 'get_context', return_value=types.SimpleNamespace(Process=FakeProcess)), \
             patch.object(biliuprs_mod.stream_gears, 'upload', return_value={'aid': 1003, 'bvid': 'BV1test1003'}), \
             patch.object(webup_mod.time, 'sleep'), \
             patch.object(webup_mod, 'BiliBili', FakeSeasonBili):
            res = up.upload([file_item])

        self.assertEqual(res, [file_item])
        self.assertEqual(len(added_seasons), 1)
        sec_id, episodes, csrf = added_seasons[0]
        self.assertEqual(sec_id, 5566)
        self.assertEqual(csrf, 'csrf_1')
        self.assertEqual(
            episodes,
            [{'aid': 1003, 'cid': 2003, 'title': 'My Stream Title', 'charging_pay': 0}],
        )

    def test_upload_lines_tid_v2_and_stream_gears_result_pipe(self):
        # 1. stream_gears_upload 映射新线路并回传 aid/bvid
        sent = []

        class RecordingConn:
            def send(self, msg):
                sent.append(msg)

            def close(self):
                pass

        fake_lines = types.SimpleNamespace(
            Cnbldsa='LINE_CNBLDSA',
            Estx='LINE_ESTX',
            Akbd='LINE_AKBD',
        )
        captured_kw = {}

        def fake_sg_upload(*a, **kw):
            captured_kw.update(kw)
            return {'aid': 998877, 'bvid': 'BV1new'}

        with patch.object(biliuprs_mod.stream_gears, 'UploadLine', fake_lines), \
             patch.object(biliuprs_mod.stream_gears, 'upload', side_effect=fake_sg_upload):
            biliuprs_mod.stream_gears_upload(
                RecordingConn(),
                'cnbldsa',
                video_path=['a.flv'],
                tid_v2=2001,
            )
        self.assertEqual(captured_kw['line'], 'LINE_CNBLDSA')
        self.assertEqual(captured_kw['tid_v2'], 2001)
        self.assertEqual(sent, [{'ok': True, 'result': {'aid': 998877, 'bvid': 'BV1new'}}])

        # 2. bili_webup._build_submit_payload 仅在设置 tid_v2 时提交该字段
        data_without = webup_mod.Data(title='t1', tid=171)
        bili_without = webup_mod.BiliBili(data_without)
        self.assertNotIn('tid_v2', bili_without._build_submit_payload())
        bili_without.close()

        data_with = webup_mod.Data(title='t2', tid=171, tid_v2=2001)
        bili_with = webup_mod.BiliBili(data_with)
        self.assertEqual(bili_with._build_submit_payload()['tid_v2'], 2001)
        bili_with.close()

        # 3. bilibili 原画选流改写（cn-gotcha01 替换 + force_source 去二压后缀与 sk 截断）
        import biliup.plugins.bilibili as bili_live_mod

        replaced = bili_live_mod._replace_cn01_stream_url(
            'https://d1--cn-gotcha01.bilivideo.com/live-bvc/1/live_1_2_bluray.m3u8?sk=0123456789abcdef0123456789abcdef9999&suffix=bluray',
            'cn-jxnc-cm-01-16',
        )
        self.assertTrue(replaced.startswith('https://cn-jxnc-cm-01-16.bilivideo.com/live-bvc/1/'))
        forced = bili_live_mod._rewrite_force_source_url(replaced)
        self.assertIn('/live_1_2.m3u8?', forced)
        self.assertIn('sk=0123456789abcdef0123456789abcdef&', forced)
        self.assertIsNone(
            bili_live_mod._rewrite_force_source_url(
                'https://cn-jxnc-cm-01-16.bilivideo.com/live-bvc/1/live_1_2.m3u8?suffix=origin'
            )
        )

    def test_review_fixes_positional_api_endpoint_fallback_sync_lines_and_force_source_scope(self):
        import biliup.plugins.stream_gears as sg_mod
        import biliup.plugins.bili_webup_sync as sync_mod
        import biliup.plugins.bilibili as bili_live_mod

        # 1. Positional constructor compatibility after appending tid_v2 at the end
        base_data = self._base_data()
        u_rs = biliuprs_mod.BiliWeb(
            'p', base_data, None, 2, None, None, '', 'AUTO', 3, 171, ['tagA'], 'cover.jpg', 'desc'
        )
        self.assertEqual(u_rs.tid, 171)
        self.assertEqual(u_rs.tags, ['tagA'])
        self.assertIsNone(u_rs.tid_v2)

        u_sg = sg_mod.BiliWeb(
            'p', base_data, None, 2, None, None, '', 'AUTO', 3, 171, ['tagB'], 'cover.jpg', 'desc'
        )
        self.assertEqual(u_sg.tid, 171)
        self.assertEqual(u_sg.tags, ['tagB'])
        self.assertIsNone(u_sg.tid_v2)

        u_web = webup_mod.BiliWeb(
            'p', base_data, None, 'cookies.json', 'web', 2, None, None, '', 'AUTO', 3, 171, ['tagC']
        )
        self.assertEqual(u_web.tid, 171)
        self.assertEqual(u_web.tags, ['tagC'])
        self.assertIsNone(u_web.tid_v2)

        # 2. bili_webup endpoint correction honors new presets via probe_url + endpoints
        with tempfile.TemporaryDirectory() as tmpdir:
            video_path = os.path.join(tmpdir, 'sample.mp4')
            with open(video_path, 'wb') as f:
                f.write(b'1234')
            bili = webup_mod.BiliBili(webup_mod.Data(title='ep-test', tid=171))
            captured_ret = {}

            async def fake_upos(file_obj, total_size, ret, tasks=3):
                captured_ret.update(ret)
                return {'filename': 'ok', 'title': 'sample', 'desc': ''}

            preupload_resp = types.SimpleNamespace(
                json=lambda: {
                    'endpoint': '//upos-cs-upcdnbda2.bilivideo.com',
                    'endpoints': [
                        '//upos-cs-upcdnbda2.bilivideo.com',
                        '//upos-cs-upcdnbldsa.bilivideo.cn',
                    ],
                    'auth': 'a',
                    'biz_id': 1,
                    'chunk_size': 4,
                    'upos_uri': 'upos://bucket/sample.mp4',
                }
            )
            try:
                with patch.object(bili._BiliBili__session, 'get', return_value=preupload_resp), \
                     patch.object(bili, 'upos', side_effect=fake_upos):
                    bili.upload_file(video_path, lines='cnbldsa', tasks=1)
                    self.assertEqual(captured_ret['endpoint'], '//upos-cs-upcdnbldsa.bilivideo.cn')
                    # Second upload on the same client must still preserve preferred_upos_cdn
                    captured_ret.clear()
                    bili.upload_file(video_path, lines='cnbldsa', tasks=1)
                    self.assertEqual(captured_ret['endpoint'], '//upos-cs-upcdnbldsa.bilivideo.cn')
            finally:
                bili.close()

        # 3. bili_webup_sync recognizes newly added presets without falling back to probe()
        self.assertIn('cnbldsa', sync_mod._UPOS_PRESET_LINES)
        self.assertIn('estx', sync_mod._UPOS_PRESET_LINES)
        self.assertIn('akbd', sync_mod._UPOS_PRESET_LINES)
        sync_bili = sync_mod.BiliBili(sync_mod.Data())
        stop_ev = sync_mod.threading.Event()
        try:
            with patch.object(sync_bili, 'probe', side_effect=AssertionError('should not probe preset line')), \
                 patch.object(
                     sync_bili._BiliBili__session,
                     'get',
                     return_value=types.SimpleNamespace(json=lambda: {}),
                 ):
                sync_bili.upload_stream(
                    sync_mod.queue.SimpleQueue(),
                    'seg.flv',
                    4,
                    lines='cnbldsa',
                    stop_event=stop_ev,
                )
            self.assertTrue(stop_ev.is_set())
            self.assertEqual(sync_bili._auto_os['probe_url'], '//upos-cs-upcdnbldsa.bilivideo.cn/OK')
        finally:
            sync_bili._BiliBili__session.close()

        # 3b. bili_webup_sync propagates tid_v2 through BiliWebAsync.upload() into submitted payload
        submitted_payloads = []
        captured_videos = []

        class FakeSyncBili(sync_mod.BiliBili):
            def login(self, persistence_path, user_cookie):
                pass

            def upload_stream(
                self,
                stream_queue,
                file_name,
                total_size,
                lines='AUTO',
                videos=None,
                stop_event=None,
                file_name_callback=None,
                submit_api=None,
                cancel_event=None,
            ):
                captured_videos.append(videos)
                with patch.object(
                    self._BiliBili__session,
                    'get',
                    return_value=types.SimpleNamespace(json=lambda: {}),
                ), patch.object(
                    self,
                    'submit_web',
                    side_effect=lambda payload, edit=False: (
                        submitted_payloads.append(dict(payload)),
                        {'code': 0},
                    )[1],
                ):
                    self.submit(submit_api='web', videos=videos)
                self._BiliBili__session.close()

        with patch.object(sync_mod, 'BiliBili', FakeSyncBili):
            for tid_v2_val in (None, 2001):
                vq = sync_mod.queue.SimpleQueue()
                vq.put(b'x' * 16)
                vq.put(None)
                sync_up = sync_mod.BiliWebAsync(
                    'p',
                    base_data,
                    tid=171,
                    video_queue=vq,
                    tid_v2=tid_v2_val,
                )
                sync_up.upload(
                    total_size=16,
                    stop_event=sync_mod.threading.Event(),
                    output_prefix='seg',
                )

        self.assertIsNone(captured_videos[0].tid_v2)
        self.assertNotIn('tid_v2', submitted_payloads[0])
        self.assertEqual(captured_videos[1].tid_v2, 2001)
        self.assertEqual(submitted_payloads[1]['tid_v2'], 2001)

        # 4. bilibili bili_force_source restricted to TS/FMP4 cn-gotcha01 streams
        plugin = object.__new__(bili_live_mod.Bililive)
        plugin.bili_replace_cn01 = ['cn-jxnc-cm-01-16']
        plugin.bili_force_source = True
        plugin.bili_protocol = 'hls_fmp4'

        async def fake_healthy(url):
            return url

        plugin.acheck_url_healthy = fake_healthy
        bluray_cn01 = 'https://d1--cn-gotcha01.bilivideo.com/live-bvc/1/live_1_2_bluray.m3u8?sk=0123456789abcdef0123456789abcdef9999&suffix=bluray'
        bluray_cn204 = 'https://d1--cn-gotcha204.bilivideo.com/live-bvc/1/live_1_2_bluray.m3u8?sk=0123456789abcdef0123456789abcdef9999&suffix=bluray'
        bluray_flv = 'https://d1--cn-gotcha01.bilivideo.com/live-bvc/1/live_1_2_bluray.flv?sk=0123456789abcdef0123456789abcdef9999&suffix=bluray'

        async def _verify_rewrites():
            # Allowed: hls_fmp4 + cn-gotcha01 (even after cn01 host replacement)
            res_ok, verified_ok = await plugin._apply_origin_stream_rewrites(
                'cn-gotcha01', bluray_cn01, 10000, effective_protocol='hls_fmp4'
            )
            self.assertTrue(verified_ok)
            self.assertIn('/live_1_2.m3u8?', res_ok)
            self.assertTrue(res_ok.startswith('https://cn-jxnc-cm-01-16.bilivideo.com/'))

            # Disallowed: FLV protocol (e.g. stream or fallback from hls_fmp4)
            plugin.bili_replace_cn01 = None
            res_flv, verified_flv = await plugin._apply_origin_stream_rewrites(
                'cn-gotcha01', bluray_flv, 10000, effective_protocol='stream'
            )
            self.assertFalse(verified_flv)
            self.assertEqual(res_flv, bluray_flv)

            # Disallowed: non-cn-gotcha01 CDN
            res_cdn, verified_cdn = await plugin._apply_origin_stream_rewrites(
                'cn-gotcha204', bluray_cn204, 10000, effective_protocol='hls_fmp4'
            )
            self.assertFalse(verified_cdn)
            self.assertEqual(res_cdn, bluray_cn204)

            # Malformed replacement entry must be skipped without aborting selection
            plugin.bili_replace_cn01 = ['https://[invalid', '[invalid:host', 'cn-jxnc-cm-01-16']
            plugin.bili_force_source = False
            res_skip, verified_skip = await plugin._apply_origin_stream_rewrites(
                'cn-gotcha01', bluray_cn01, 10000, effective_protocol='hls_fmp4'
            )
            self.assertTrue(verified_skip)
            self.assertTrue(res_skip.startswith('https://cn-jxnc-cm-01-16.bilivideo.com/'))

        asyncio.run(_verify_rewrites())

        # 5. _validate_upload_streamer_payload enforces u16/u32 bounds on tid and tid_v2
        from aiohttp import web as aiohttp_web
        from biliup.web import _validate_upload_streamer_payload

        _validate_upload_streamer_payload(
            {'template_name': 'ok', 'tags': ['a'], 'tid': 65535, 'tid_v2': 4294967295}
        )
        _validate_upload_streamer_payload(
            {'template_name': 'ok0', 'tags': ['a'], 'tid': 0, 'tid_v2': 0}
        )
        for bad in (
            {'template_name': 'bad1', 'tags': ['a'], 'tid_v2': -1},
            {'template_name': 'bad2', 'tags': ['a'], 'tid_v2': 4294967296},
            {'template_name': 'bad3', 'tags': ['a'], 'tid': -1},
            {'template_name': 'bad4', 'tags': ['a'], 'tid': 65536},
        ):
            with self.assertRaises(aiohttp_web.HTTPBadRequest):
                _validate_upload_streamer_payload(bad)

    async def test_bili_webup_probe_chunk_and_upos_raise_on_exhaustion(self):
        bili = webup_mod.BiliBili(webup_mod.Data())
        session = bili._BiliBili__session

        # 1. probe 跳过非 200 和连接异常，命中后续正常线路
        probe_resp = types.SimpleNamespace(
            json=lambda: {
                'probe': {'get': True},
                'lines': [
                    {'probe_url': '//line1.example/probe', 'query': 'q1'},
                    {'probe_url': '//line2.example/probe', 'query': 'q2'},
                    {'probe_url': '//line3.example/probe', 'query': 'q3'},
                ],
            }
        )

        def fake_request(method, url, **kwargs):
            if 'line1' in url:
                return types.SimpleNamespace(status_code=503)
            if 'line2' in url:
                raise requests.ConnectionError('line2 down')
            return types.SimpleNamespace(status_code=200)

        with patch.object(session, 'get', return_value=probe_resp), \
             patch.object(session, 'request', side_effect=fake_request):
            best = bili.probe()
        self.assertEqual(best['query'], 'q3')
        self.assertIn('cost', best)

        # 全线路失败抛 RuntimeError
        with patch.object(session, 'get', return_value=probe_resp), \
             patch.object(session, 'request', return_value=types.SimpleNamespace(status_code=500)):
            with self.assertRaises(RuntimeError):
                bili.probe()

        # 2. _upload 10 次分片重试失败后抛 RuntimeError
        chunk_attempts = 0

        async def always_fail_chunk(*args, **kwargs):
            nonlocal chunk_attempts
            chunk_attempts += 1
            raise aiohttp.ClientError('chunk failed')

        with self.assertRaises(RuntimeError):
            await bili._upload({}, io.BytesIO(b'123456'), 4, always_fail_chunk, tasks=1)
        self.assertEqual(chunk_attempts, 10)

        # 3. upos 合并重试耗尽后抛 RuntimeError
        merge_attempts = 0

        def fake_upos_post(url, params=None, json=None, headers=None, timeout=None):
            nonlocal merge_attempts
            if 'uploads' in url:
                return types.SimpleNamespace(json=lambda: {'upload_id': 'uid_1'})
            merge_attempts += 1
            return types.SimpleNamespace(json=lambda: {'OK': 0, 'error': 'merge denied'})

        ret = {
            'chunk_size': 4,
            'auth': 'tok',
            'endpoint': '//upos.example',
            'biz_id': 1,
            'upos_uri': 'upos://ugcupos/test.mp4',
        }
        buf = io.BytesIO(b'1234')
        buf.name = 'test.mp4'
        with patch.object(bili, '_upload', side_effect=lambda *a, **kw: asyncio.sleep(0)), \
             patch.object(session, 'post', side_effect=fake_upos_post), \
             patch.object(webup_mod.time, 'sleep') as sleep_mock:
            with self.assertRaises(RuntimeError):
                await bili.upos(buf, 4, ret, tasks=1)
        self.assertEqual(merge_attempts, 6)
        self.assertEqual(sleep_mock.call_count, 5)
        bili.close()

    def test_credits_to_desc_v2_handles_fewer_placeholders(self):
        credits = [
            {'username': 'alice', 'uid': 1},
            {'username': 'bob', 'uid': 2},
        ]
        plugins = [
            biliuprs_mod.BiliWeb('s', self._base_data(), description='hi @credit tail', credits=credits),
            sg_mod.BiliWeb('s', self._base_data(), description='hi @credit tail', credits=credits),
            webup_mod.BiliWeb('s', self._base_data(), description='hi @credit tail', credits=credits),
        ]
        for pl in plugins:
            desc_v2 = pl.creditsToDesc_v2()
            self.assertEqual(
                desc_v2,
                [
                    {'raw_text': 'hi ', 'biz_id': '', 'type': 1},
                    {'raw_text': 'alice', 'biz_id': '1', 'type': 2},
                    {'raw_text': '  tail', 'biz_id': '', 'type': 1},
                ],
            )

    def test_biliup_uploader_config_merge_empty_reject_and_lock_cleanup(self):
        # 1. 空文件列表直接返回 None
        self.assertIsNone(uploader_mod.biliup_uploader([], {'name': 'tpl1'}))

        # 2. 合并全局 config、忽略 data 中的 None、锁定 upload_filename 并异常清理
        config.data.update({
            'lines': 'qn',
            'threads': 6,
            'submit_api': 'client',
            'description': 'global desc',
            'dynamic': 'global dyn',
            'dolby': 1,
            'hires': 1,
            'no_reprint': 1,
            'charging_pay': 1,
            'is_only_self': 1,
        })
        busy_key = os.path.normpath('dir/busy')
        app_mod.context['upload_filename'] = [busy_key]

        captured = {}

        class FakeManualPlugin:
            def __init__(
                self,
                index,
                data,
                lines='AUTO',
                threads=3,
                submit_api='web',
                description='default desc',
                dynamic='default dyn',
                **kwargs,
            ):
                captured['index'] = index
                captured['data'] = dict(data)
                captured['lines'] = lines
                captured['threads'] = threads
                captured['submit_api'] = submit_api
                captured['description'] = description
                captured['dynamic'] = dynamic

            def upload(self, file_list):
                captured['files'] = list(file_list)
                captured['locked_during_upload'] = list(app_mod.context['upload_filename'])
                if len(file_list) > 0 and 'boom' in str(file_list[0]):
                    raise RuntimeError('manual upload boom')
                return file_list

        params = {
            'name': 'tpl1',
            'uploader': 'fake_manual',
            'lines': '',
            'threads': None,
            'submit_api': '',
            'description': '',
            'dynamic': '',
        }
        expected_free = UploadBase.FileInfo(video='./free.mp4', danmaku=None)
        with patch.dict(uploader_mod.Plugin.upload_plugins, {'fake_manual': FakeManualPlugin}):
            res = uploader_mod.biliup_uploader(['dir/busy.mp4', './free.mp4', 'free.mkv'], dict(params))
            self.assertEqual(res, [expected_free])
            self.assertIsInstance(captured['files'][0], UploadBase.FileInfo)
            self.assertEqual(captured['lines'], 'qn')
            self.assertEqual(captured['threads'], 6)
            self.assertEqual(captured['submit_api'], 'client')
            self.assertEqual(captured['description'], '')
            self.assertEqual(captured['dynamic'], '')
            self.assertEqual(captured['data']['dolby'], 1)
            self.assertEqual(json.loads(captured['data']['extra_fields']), {'is_only_self': 1})
            self.assertEqual(captured['locked_during_upload'], [busy_key, 'free'])
            self.assertEqual(app_mod.context['upload_filename'], [busy_key])

            # 异常后也要清理本次注册的锁文件，保留原有 locked 文件
            res_err = uploader_mod.biliup_uploader(['dir/boom.mp4'], dict(params))
            self.assertIsNone(res_err)
            self.assertEqual(app_mod.context['upload_filename'], [busy_key])

    def test_upload_base_start_skips_file_concurrently_claimed_before_lock(self):
        app_mod.context['upload_filename'] = []
        file_claimed = UploadBase.FileInfo(video='./race.mp4', danmaku=None)
        file_ok = UploadBase.FileInfo(video='ok.mp4', danmaku=None)
        seen_uploads = []

        class RaceUploader(UploadBase):
            def upload(self, file_list):
                seen_uploads.append(list(file_list))
                return file_list

        def _fake_file_list(index):
            # 模拟 file_list 扫描完成后、start() 进锁占位前，手动上传并发占用了 race.mp4（不同路径写法）
            app_mod.context['upload_filename'].append('race')
            return [file_claimed, file_ok]

        up = RaceUploader('race_streamer', {'format_title': 'race_title'})
        with patch.object(UploadBase, 'file_list', side_effect=_fake_file_list):
            res = up.start()

        self.assertEqual(res, [file_ok])
        self.assertEqual(seen_uploads, [[file_ok]])
        self.assertEqual(app_mod.context['upload_filename'], ['race'])

    def test_bili_web_add_to_season_polls_creator_archives_for_cid(self):
        get_calls = []
        post_calls = []
        responses = [
            # 第 1 次：刚投稿，稿件尚未分配 cid
            {
                'code': 0,
                'data': {
                    'arc_audits': [
                        {
                            'Archive': {'aid': 117830481676975, 'title': '新投稿标题'},
                            'cid_list': [],
                            'Videos': [],
                        }
                    ]
                },
            },
            # 第 2 次：创作中心已返回 cid_list
            {
                'code': 0,
                'data': {
                    'arc_audits': [
                        {
                            'Archive': {'aid': 117830481676975, 'title': '新投稿标题'},
                            'cid_list': [987654321],
                            'Videos': [],
                        }
                    ]
                },
            },
        ]

        def _fake_get(url, params=None, timeout=None):
            get_calls.append((url, params))
            payload = responses.pop(0)
            return types.SimpleNamespace(json=lambda: payload)

        def _fake_post(url, json=None, headers=None, timeout=None):
            post_calls.append((url, json, headers))
            return types.SimpleNamespace(json=lambda: {'code': 0, 'message': 'OK'})

        def _fake_login(self, persistence_path, user_cookie):
            self._BiliBili__bili_jct = 'test_csrf_token'
            self._BiliBili__session.get = _fake_get
            self._BiliBili__session.post = _fake_post

        up = webup_mod.BiliWeb(
            'streamer_a',
            self._base_data(),
            section_id=9649940,
            user_cookie='data/test.json',
        )
        file_item = UploadBase.FileInfo(video='demo.flv', danmaku=None)

        with patch.object(webup_mod.BiliBili, 'login', _fake_login), \
             patch.object(webup_mod.BiliBili, 'upload_file', return_value={'title': 'p1', 'filename': 'f1', 'desc': ''}), \
             patch.object(webup_mod.BiliBili, 'submit', return_value={'code': 0, 'data': {'aid': 117830481676975}}), \
             patch.object(webup_mod.BiliBili, 'get_video_info', side_effect=AssertionError('should not call public view api')), \
             patch.object(webup_mod.time, 'sleep') as mock_sleep:
            res = up.upload([file_item])

        self.assertEqual(res, [file_item])
        self.assertEqual(len(get_calls), 2)
        self.assertEqual(get_calls[0][0], 'https://member.bilibili.com/x/web/archives')
        mock_sleep.assert_called_once_with(5)
        self.assertEqual(len(post_calls), 1)
        post_url, post_json, post_headers = post_calls[0]
        self.assertIn('/x2/creative/web/season/section/episodes/add?csrf=test_csrf_token', post_url)
        self.assertEqual(post_json, {
            'sectionId': 9649940,
            'episodes': [{
                'aid': 117830481676975,
                'cid': 987654321,
                'title': '新投稿标题',
                'charging_pay': 0,
            }],
            'csrf': 'test_csrf_token',
        })
        self.assertEqual(post_headers.get('Origin'), 'https://member.bilibili.com')
        self.assertEqual(
            post_headers.get('Referer'),
            'https://member.bilibili.com/platform/upload-manager/article',
        )


if __name__ == '__main__':
    unittest.main()
