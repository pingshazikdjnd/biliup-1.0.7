import asyncio
import copy
import errno
import importlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientSession, WSCloseCode, WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from biliup.config import config


def _bootstrap_modules():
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
        import biliup.common.tools as tools_mod
        import biliup.plugins.bilibili as bilibili_mod
        import biliup.plugins.douyu as douyu_mod
        import biliup.uploader as uploader_mod
        import biliup.web as web_mod
        from biliup.database.models import BaseModel, Configuration, LiveStreamers, UploadStreamers
        return (
            app_mod,
            tools_mod,
            bilibili_mod,
            douyu_mod,
            uploader_mod,
            web_mod,
            BaseModel,
            Configuration,
            LiveStreamers,
            UploadStreamers,
        )
    finally:
        asyncio.get_running_loop = orig_get_running_loop
        temp_loop.close()


(
    app_mod,
    tools_mod,
    bilibili_mod,
    douyu_mod,
    uploader_mod,
    web_mod,
    BaseModel,
    Configuration,
    LiveStreamers,
    UploadStreamers,
) = _bootstrap_modules()


class TestWebSecurityAndCrud(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._orig_password = web_mod.GLOBAL_PASSWORD
        self._orig_cwd = os.getcwd()
        self._config_snapshot = {
            k: (v if k == 'PluginInfo' else copy.deepcopy(v))
            for k, v in config.data.items()
        }
        self._context_snapshot = {
            k: (v if k == 'PluginInfo' else copy.deepcopy(v))
            for k, v in app_mod.context.items()
        }
        self._tmpdir = tempfile.TemporaryDirectory()
        os.chdir(self._tmpdir.name)

        self._engine = create_engine('sqlite:///:memory:')
        BaseModel.metadata.create_all(self._engine)
        self._TestSession = sessionmaker(bind=self._engine, autocommit=False)

    async def asyncTearDown(self):
        web_mod._shutdown_qr_pool()
        self._engine.dispose()
        os.chdir(self._orig_cwd)
        self._tmpdir.cleanup()
        web_mod.set_global_password(self._orig_password)
        config.data.clear()
        config.data.update(self._config_snapshot)
        app_mod.context.clear()
        app_mod.context.update(self._context_snapshot)

    async def _make_client(self, password=None) -> TestClient:
        app = web_mod.create_app(password=password, static_dir=self._tmpdir.name)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def test_post_users_validation(self):
        client = await self._make_client(password=None)

        with patch.object(web_mod, 'SessionLocal', self._TestSession):
            # 非法 JSON 与非对象请求体 -> 400
            bad_json = await client.post('/v1/users', data=b'{not-json')
            self.assertEqual(bad_json.status, 400)
            bad_body = await client.post('/v1/users', json=['not-a-dict'])
            self.assertEqual(bad_body.status, 400)

            # 仅允许 bilibili-cookies，禁止注入 config 等重复配置键
            for bad_platform in ['config', 'other', '', None]:
                resp = await client.post(
                    '/v1/users',
                    json={'platform': bad_platform, 'value': 'cookies.json'},
                )
                self.assertEqual(resp.status, 400, f'platform={bad_platform!r} should be rejected')

            # 非法路径校验：空值、非字符串、空字节/控制符、.. 穿越、非 .json、敏感绝对路径、UNC
            invalid_values = [
                None,
                123,
                '',
                '   ',
                'cookies.json\x00.txt',
                'a\x00b.json',
                'a\nb.json',
                '../cookies.json',
                'data/../cookies.json',
                '..\\cookies.json',
                'data\\..\\cookies.json',
                'cookies.txt',
                '/etc/passwd',
                '.json',
                'data/.json',
                '//server/share/cookies.json',
                '\\\\server\\share\\cookies.json',
                '/etc/shadow.json',
                '/proc/self/environ.json',
                '/var/run/secret.json',
                'C:\\Windows\\System32\\a.json',
                'c:/Program Files/app/a.json',
                ' /etc/shadow.json',
                ' //server/share/a.json',
                ' C:/Windows/System32/a.json',
                'C:../secret.json',
                'C:Windows/System32/a.json',
                '/Windows/System32/a.json',
                '\\Windows\\System32\\a.json',
                '/Program Files/app/a.json',
                '\\ProgramData\\secret.json',
                'cookies.json ',
            ]
            for bad_val in invalid_values:
                resp = await client.post(
                    '/v1/users',
                    json={'platform': 'bilibili-cookies', 'value': bad_val},
                )
                self.assertEqual(resp.status, 400, f'value={bad_val!r} should be rejected')

            with self._TestSession() as db:
                self.assertEqual(db.scalars(select(Configuration)).all(), [])

            # 合法路径放行（含含双点的正常文件名与非敏感绝对路径）
            valid_values = [
                'cookies.json',
                '/root/cookies.json',
                'data/123456.json',
                'data/user..1.json',
                '/data/cookies.json',
                'data\\123456.JSON',
            ]
            for ok_val in valid_values:
                resp = await client.post(
                    '/v1/users',
                    json={'platform': 'bilibili-cookies', 'value': ok_val},
                )
                self.assertEqual(resp.status, 200, f'value={ok_val!r} should succeed')
                payload = await resp.json()
                self.assertEqual(payload[0]['value'], ok_val)
                self.assertEqual(payload[0]['platform'], 'bilibili-cookies')

    async def test_cookie_symlink_validation_blocks_sensitive_and_non_json_targets(self):
        client = await self._make_client(password=None)

        good_cookie = os.path.join(self._tmpdir.name, 'good_cookies.json')
        secret_txt = os.path.join(self._tmpdir.name, 'secret.txt')
        with open(good_cookie, 'w', encoding='utf-8') as f:
            f.write('{}')
        with open(secret_txt, 'w', encoding='utf-8') as f:
            f.write('secret')

        link_non_json = 'evil_non_json.json'
        link_sensitive = 'evil_sys.json'
        link_ok = 'ok_link.json'

        created_real_symlinks = False
        try:
            os.symlink(secret_txt, link_non_json)
            os.symlink(
                'C:\\Windows\\System32\\a.json' if os.name == 'nt' else '/etc/shadow.json',
                link_sensitive,
            )
            os.symlink(good_cookie, link_ok)
            created_real_symlinks = True
        except OSError:
            created_real_symlinks = False

        with patch.object(web_mod, 'SessionLocal', self._TestSession):
            with self._TestSession() as db:
                db.add(Configuration(key='bilibili-cookies', value=link_non_json))
                db.commit()

            if created_real_symlinks:
                self.assertFalse(web_mod._validate_cookie_file_path(link_non_json))
                self.assertFalse(web_mod._validate_cookie_file_path(link_sensitive))
                self.assertTrue(web_mod._validate_cookie_file_path(link_ok))
                self.assertFalse(web_mod._is_registered_cookie_file(link_non_json))

                resp_bad = await client.post(
                    '/v1/users',
                    json={'platform': 'bilibili-cookies', 'value': link_non_json},
                )
                self.assertEqual(resp_bad.status, 400)
                resp_sys = await client.post(
                    '/v1/users',
                    json={'platform': 'bilibili-cookies', 'value': link_sensitive},
                )
                self.assertEqual(resp_sys.status, 400)
                resp_ok = await client.post(
                    '/v1/users',
                    json={'platform': 'bilibili-cookies', 'value': link_ok},
                )
                self.assertEqual(resp_ok.status, 200)
            else:
                # Windows 未开开发者模式导致 os.symlink 返回 1314 时，使用受控 mock 覆盖软链接目标校验分支
                def fake_islink(p):
                    return str(p).replace('\\', '/') in {link_non_json, link_sensitive, link_ok}

                def fake_realpath(p):
                    if p == link_non_json:
                        return os.path.abspath(secret_txt)
                    if p == link_sensitive:
                        return '/etc/shadow.json'
                    if p == link_ok:
                        return os.path.abspath(good_cookie)
                    return os.path.abspath(p)

                with patch('biliup.web.os.path.islink', side_effect=fake_islink), \
                        patch('biliup.web.os.path.realpath', side_effect=fake_realpath):
                    self.assertFalse(web_mod._validate_cookie_file_path(link_non_json))
                    self.assertFalse(web_mod._validate_cookie_file_path(link_sensitive))
                    self.assertTrue(web_mod._validate_cookie_file_path(link_ok))
                    self.assertFalse(web_mod._is_registered_cookie_file(link_non_json))

                    resp_bad = await client.post(
                        '/v1/users',
                        json={'platform': 'bilibili-cookies', 'value': link_non_json},
                    )
                    self.assertEqual(resp_bad.status, 400)
                    resp_sys = await client.post(
                        '/v1/users',
                        json={'platform': 'bilibili-cookies', 'value': link_sensitive},
                    )
                    self.assertEqual(resp_sys.status, 400)
                    resp_ok = await client.post(
                        '/v1/users',
                        json={'platform': 'bilibili-cookies', 'value': link_ok},
                    )
                    self.assertEqual(resp_ok.status, 200)

    async def test_crud_missing_record_returns_400_or_404(self):
        client = await self._make_client(password=None)

        with self._TestSession() as db:
            us = UploadStreamers(template_name='tpl1', tags=['tag1'])
            cfg_row = Configuration(key='config', value='{"delay": 0}')
            user_row = Configuration(key='bilibili-cookies', value='data/u1.json')
            db.add_all([us, cfg_row, user_row])
            db.commit()
            us_id = us.id
            cfg_id = cfg_row.id
            user_id = user_row.id

        with patch.object(web_mod, 'SessionLocal', self._TestSession):
            # POST /v1/streamers 不存在的 upload_id -> 400
            bad_streamer = await client.post(
                '/v1/streamers',
                json={
                    'url': 'https://live.bilibili.com/100',
                    'remark': '主播A',
                    'upload_id': 999999,
                },
            )
            self.assertEqual(bad_streamer.status, 400)
            with self._TestSession() as db:
                self.assertEqual(db.scalars(select(LiveStreamers)).all(), [])

            # GET /v1/upload/streamers/{id} 查不到 -> 404；存在 -> 200
            missing_tpl = await client.get('/v1/upload/streamers/999999')
            self.assertEqual(missing_tpl.status, 404)
            ok_tpl = await client.get(f'/v1/upload/streamers/{us_id}')
            self.assertEqual(ok_tpl.status, 200)
            self.assertEqual((await ok_tpl.json())['template_name'], 'tpl1')

            # DELETE /v1/users/{id} 查不到 -> 404
            missing_user = await client.delete('/v1/users/999999')
            self.assertEqual(missing_user.status, 404)

            # DELETE /v1/users/{id} 指向非 bilibili-cookies (config) -> 404 且不删除
            del_cfg = await client.delete(f'/v1/users/{cfg_id}')
            self.assertEqual(del_cfg.status, 404)
            with self._TestSession() as db:
                self.assertIsNotNone(db.get(Configuration, cfg_id))

            # DELETE /v1/users/{id} 指向存在的 bilibili-cookies -> 200 且删除
            del_user = await client.delete(f'/v1/users/{user_id}')
            self.assertEqual(del_user.status, 200)
            with self._TestSession() as db:
                self.assertIsNone(db.get(Configuration, user_id))

    async def test_get_status_allowlist_excludes_secrets(self):
        client = await self._make_client(password=None)

        app_mod.context.clear()
        app_mod.context.update({
            'url_upload_count': {'https://live.bilibili.com/1': 2},
            'upload_filename': ['video_a'],
            'file_upload_count': {'video_a.flv': 1},
            'sync_downloader_map': {'room1': 'sync'},
            'notify_smtp_pass': 'SUPER_SECRET_SMTP_PASS',
            'user': {'bili_cookie': {'SESSDATA': 'SECRET_SESSDATA'}, 'password': 'SECRET_USER_PASS'},
            'streamers': {'room1': {'override': {'cookie': 'SECRET_OVERRIDE_COOKIE'}}},
            'PluginInfo': object(),
        })

        resp = await client.get('/v1/status')
        self.assertEqual(resp.status, 200)
        raw_text = await resp.text()
        data = json.loads(raw_text)

        self.assertEqual(
            set(data.keys()),
            {
                'version',
                'url_upload_count',
                'upload_filename',
                'file_upload_count',
                'sync_downloader_map',
            },
        )
        self.assertEqual(data['url_upload_count'], {'https://live.bilibili.com/1': 2})
        self.assertEqual(data['upload_filename'], ['video_a'])
        self.assertEqual(data['file_upload_count'], {'video_a.flv': 1})
        self.assertEqual(data['sync_downloader_map'], {'room1': 'sync'})
        for secret in (
            'notify_smtp_pass',
            'SUPER_SECRET_SMTP_PASS',
            'SECRET_SESSDATA',
            'SECRET_USER_PASS',
            'SECRET_OVERRIDE_COOKIE',
        ):
            self.assertNotIn(secret, raw_text)


class TestBoundaryAndPluginFixes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._orig_cwd = os.getcwd()
        self._tmpdir = tempfile.TemporaryDirectory()
        os.chdir(self._tmpdir.name)
        self._config_snapshot = {
            k: (v if k == 'PluginInfo' else copy.deepcopy(v))
            for k, v in config.data.items()
        }
        self._douyu_cache_snapshot = dict(douyu_mod._REAL_RID_CACHE)
        douyu_mod._REAL_RID_CACHE.clear()

    async def asyncTearDown(self):
        os.chdir(self._orig_cwd)
        self._tmpdir.cleanup()
        config.data.clear()
        config.data.update(self._config_snapshot)
        douyu_mod._REAL_RID_CACHE.clear()
        douyu_mod._REAL_RID_CACHE.update(self._douyu_cache_snapshot)

    def test_merge_dict_ignores_non_dict_json_and_values(self):
        self.assertEqual(
            uploader_mod.merge_dict(
                '123',
                'true',
                'null',
                '"hello"',
                '[1, 2, 3]',
                '[["k", "v"]]',
                '{invalid json',
                None,
                123,
                ['x'],
            ),
            {},
        )
        self.assertEqual(
            uploader_mod.merge_dict(
                '{"a": 1}',
                'null',
                '[1, 2]',
                '{"b": 2}',
                {'c': 3},
            ),
            {'a': 1, 'b': 2, 'c': 3},
        )

    async def test_douyu_acheck_stream_offloads_get_real_rid_to_thread(self):
        url = 'https://www.douyu.com/non_numeric_room'
        loop_thread_id = threading.get_ident()
        observed_thread_ids = []

        def fake_requests_get(*args, **kwargs):
            observed_thread_ids.append(threading.get_ident())
            return SimpleNamespace(text='window.$ROOM = {"roomInfo":{"rid":888999}}')

        fake_requests = SimpleNamespace(get=fake_requests_get)
        fake_betard_resp = MagicMock()
        fake_betard_resp.text = json.dumps({'room': {'show_status': 2}})

        orig_to_thread = asyncio.to_thread
        to_thread_calls = []

        async def spy_to_thread(func, *args, **kwargs):
            to_thread_calls.append((func, args, kwargs))
            return await orig_to_thread(func, *args, **kwargs)

        d = douyu_mod.Douyu('douyu_test', url)
        with patch.dict(sys.modules, {'requests': fake_requests}), \
             patch.object(douyu_mod.asyncio, 'to_thread', side_effect=spy_to_thread), \
             patch.object(douyu_mod.client, 'get', new=AsyncMock(return_value=fake_betard_resp)):
            is_live = await d.acheck_stream(is_check=True)

        self.assertFalse(is_live)
        self.assertEqual(len(to_thread_calls), 1)
        self.assertIs(to_thread_calls[0][0], douyu_mod._get_real_rid)
        self.assertEqual(to_thread_calls[0][1], (url,))
        self.assertEqual(len(observed_thread_ids), 1)
        self.assertNotEqual(observed_thread_ids[0], loop_thread_id)
        self.assertEqual(douyu_mod._REAL_RID_CACHE.get(url), '888999')

    def test_linux_birth_timestamp_hardening_and_single_stat(self):
        fname = '-leading-dash.flv'
        mtime_ts = 1700001234.0
        birth_ts = 1700000000.0
        fake_stat = SimpleNamespace(st_mtime=mtime_ts, st_ctime=mtime_ts)

        # 1. 有 birth time 时，stat 参数安全、带 stderr=DEVNULL 和 timeout=5，且 os.stat 仅调一次
        with patch('biliup.common.tools.os.stat', return_value=fake_stat) as stat_mock, \
             patch('biliup.common.tools.platform.system', return_value='Linux'), \
             patch('biliup.common.tools.subprocess.check_output', return_value=f'{birth_ts}\n'.encode('utf-8')) as co_mock:
            self.assertEqual(tools_mod.get_file_create_timestamp(fname), birth_ts)
            stat_mock.assert_called_once_with(fname)
            co_mock.assert_called_once_with(
                ['stat', '-c', '%W', '--', fname],
                stderr=subprocess.DEVNULL,
                timeout=5,
            )

        # 2. 返回 0 回退到 mtime 时，os.stat 也只调一次
        with patch('biliup.common.tools.os.stat', return_value=fake_stat) as stat_mock, \
             patch('biliup.common.tools.platform.system', return_value='Linux'), \
             patch('biliup.common.tools.subprocess.check_output', return_value=b'0\n'):
            self.assertEqual(tools_mod.get_file_create_timestamp(fname), mtime_ts)
            stat_mock.assert_called_once_with(fname)

        # 3. stat 超时时优雅回退到 mtime 且 os.stat 只调一次
        with patch('biliup.common.tools.os.stat', return_value=fake_stat) as stat_mock, \
             patch('biliup.common.tools.platform.system', return_value='Linux'), \
             patch('biliup.common.tools.subprocess.check_output', side_effect=subprocess.TimeoutExpired('stat', 5)):
            self.assertEqual(tools_mod.get_file_create_timestamp(fname), mtime_ts)
            stat_mock.assert_called_once_with(fname)

    def test_bilibili_parse_master_m3u8_preserves_qn_zero_and_filters_empty_buckets(self):
        bili = bilibili_mod.Bililive('bili_test', 'https://live.bilibili.com/12345')

        # 1. 保留 BILI-QN=0
        m3u8_qn_zero = (
            '#EXTM3U\n'
            '#EXT-X-STREAM-INF:CODECS="avc1.640028",BILI-QN=0\n'
            'https://cdn.example.com/live-bvc/1/live_0.m3u8?cdn=tx&suffix=origin\n'
        )
        parsed_zero = bili.parse_master_m3u8(m3u8_qn_zero)
        self.assertIn(0, parsed_zero)
        self.assertIn('tx', parsed_zero[0])

        # 2. 过滤无有效 CDN URL 的空清晰度桶，且缺少 CODECS 时不会抛 KeyError
        m3u8_mixed = (
            '#EXTM3U\n'
            '#EXT-X-STREAM-INF:CODECS="avc1.640028",BILI-QN=10000\n'
            'https://cdn.example.com/live-bvc/1/live_10000.m3u8?cdn=hw&suffix=origin\n'
            '#EXT-X-STREAM-INF:CODECS="avc1.640028",BILI-QN=250\n'
            'https://cdn.example.com/live-bvc/1/live_250.m3u8?suffix=origin\n'
            '#EXT-X-STREAM-INF:CODECS="avc1.640028",BILI-QN=150\n'
            '#EXT-X-STREAM-INF:BILI-QN=80\n'
            'https://cdn.example.com/live-bvc/1/live_80.m3u8?cdn=tx&suffix=origin\n'
        )
        parsed_mixed = bili.parse_master_m3u8(m3u8_mixed)
        self.assertEqual(list(parsed_mixed.keys()), [10000])
        self.assertIn('hw', parsed_mixed[10000])
        self.assertTrue(all(bool(v) for v in parsed_mixed.values()))


class TestDaemonShutdownAndApiValidationFixes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._orig_cwd = os.getcwd()
        self._orig_password = web_mod.GLOBAL_PASSWORD
        self._tmpdir = tempfile.TemporaryDirectory()
        os.chdir(self._tmpdir.name)
        self._config_snapshot = {
            k: (v if k == 'PluginInfo' else copy.deepcopy(v))
            for k, v in config.data.items()
        }
        self._context_snapshot = {
            k: (v if k == 'PluginInfo' else copy.deepcopy(v))
            for k, v in app_mod.context.items()
        }
        self._engine = create_engine(
            f'sqlite:///{os.path.join(self._tmpdir.name, "test_sec_boundary.sqlite3")}',
            connect_args={'check_same_thread': False},
        )
        BaseModel.metadata.create_all(self._engine)
        self._TestSession = sessionmaker(bind=self._engine, autocommit=False)

        import biliup.handler as handler_mod
        handler_mod.clear_pending_soft_upload_urls()
        handler_mod.reset_upload_shutdown()

    async def asyncTearDown(self):
        import biliup.handler as handler_mod
        handler_mod.clear_pending_soft_upload_urls()
        handler_mod.reset_upload_shutdown()
        web_mod._shutdown_qr_pool()
        web_mod.set_global_password(self._orig_password)
        self._engine.dispose()
        os.chdir(self._orig_cwd)
        self._tmpdir.cleanup()
        config.data.clear()
        config.data.update(self._config_snapshot)
        app_mod.context.clear()
        app_mod.context.update(self._context_snapshot)

    async def test_ws_logs_closes_quickly_on_runner_cleanup(self):
        log_path = os.path.join(self._tmpdir.name, 'ds_update.log')
        with open(log_path, 'wb') as f:
            f.write('首行日志\n'.encode('utf-8'))

        args = SimpleNamespace(
            password=None,
            static_dir=self._tmpdir.name,
            no_access_log=True,
            host='127.0.0.1',
            port=0,
        )
        runner = await web_mod.service(args)
        try:
            self.assertEqual(runner._shutdown_timeout, 5.0)
            bound_port = next(iter(runner.sites))._server.sockets[0].getsockname()[1]
            async with ClientSession() as session:
                async with session.ws_connect(f'http://127.0.0.1:{bound_port}/ws/logs?file=ds_update.log') as ws:
                    first = await asyncio.wait_for(ws.receive_str(), timeout=2.0)
                    self.assertEqual(first, '首行日志')
                    self.assertEqual(len(runner.app[web_mod.WS_LOGS_KEY]), 1)

                    t0 = time.monotonic()
                    await runner.cleanup()
                    elapsed = time.monotonic() - t0
                    self.assertLess(elapsed, 2.0)
                    self.assertEqual(len(runner.app[web_mod.WS_LOGS_KEY]), 0)

                    close_msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
                    self.assertIn(close_msg.type, (WSMsgType.CLOSE, WSMsgType.CLOSED))
                    if close_msg.type == WSMsgType.CLOSE:
                        self.assertEqual(close_msg.data, WSCloseCode.GOING_AWAY)
        finally:
            await runner.cleanup()

    def test_daemon_stop_sends_single_sigterm_before_smooth_exit(self):
        import biliup.common.Daemon as daemon_mod

        pidfile = os.path.join(self._tmpdir.name, 'single_sigterm.pid')
        with open(pidfile, 'w', encoding='utf-8') as f:
            f.write('51234\n')

        live_proc = MagicMock()
        live_proc.is_running.return_value = True
        live_proc.status.return_value = daemon_mod.psutil.STATUS_RUNNING
        live_proc.name.return_value = 'biliup'
        live_proc.cmdline.return_value = ['biliup', 'start']

        kill_sigs = []
        probe_calls = [0]

        def _fake_os_kill(target_pid, sig):
            probe_calls[0] += 1
            if probe_calls[0] <= 2:
                return None
            raise OSError(errno.ESRCH, 'No such process')

        d = daemon_mod.Daemon(pidfile, lambda: None)
        with patch.object(daemon_mod.psutil, 'pid_exists', return_value=True), \
                patch.object(daemon_mod.psutil, 'Process', return_value=live_proc), \
                patch.object(daemon_mod.os, 'getpgid', create=True, return_value=51234), \
                patch.object(daemon_mod.os, 'killpg', create=True, side_effect=lambda _pgid, sig: kill_sigs.append(sig)), \
                patch.object(daemon_mod.os, 'kill', create=True, side_effect=_fake_os_kill), \
                patch.object(daemon_mod.time, 'sleep') as sleep_mock:
            d.stop()

        self.assertEqual(kill_sigs, [daemon_mod.SIGTERM])
        self.assertEqual(probe_calls[0], 3)
        self.assertEqual(sleep_mock.call_count, 2)
        self.assertFalse(os.path.exists(pidfile))

    async def test_request_upload_shutdown_aborts_delay_and_main_shutdown_order(self):
        import biliup.__main__ as main_mod
        import biliup.handler as handler_mod
        from biliup.engine.event import Event
        from biliup.engine.upload import UploadBase

        url = 'https://live.test/shutdown_delay'
        name = 'shutdown_up'
        with open('shutdown_seg.flv', 'wb') as f:
            f.write(b'video-bytes')
        mock_file = UploadBase.FileInfo(video='shutdown_seg.flv', danmaku=None)
        config['delay'] = 30
        config['max_upload_limit'] = 5
        config['streamers'] = {name: {'url': url}}
        app_mod.context['url_upload_count'] = {url: 0}
        app_mod.context['file_upload_count'] = {'shutdown_seg.flv': 0}
        app_mod.context['PluginInfo'] = MagicMock()
        app_mod.context['PluginInfo'].url_status = {url: 0}

        errors = []
        with patch('biliup.handler.SessionLocal', side_effect=RuntimeError('skip db')), \
                patch('biliup.handler.UploadBase.file_list', return_value=[mock_file]), \
                patch('biliup.handler.UploadBase.get_max_upload_count', return_value=0), \
                patch('biliup.handler.upload') as mock_upload, \
                patch('biliup.handler.uploaded') as mock_uploaded:

            def _worker():
                try:
                    handler_mod.process_upload(Event(handler_mod.UPLOAD, ({'name': name, 'url': url, 'title': 't'},)))
                except Exception as exc:
                    errors.append(exc)

            t = threading.Thread(target=_worker)
            t.start()

            deadline = time.monotonic() + 2.0
            waiting = False
            while time.monotonic() < deadline:
                with handler_mod._soft_upload_lock:
                    waiting = url in handler_mod._upload_delay_events
                if waiting:
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(waiting)

            t0 = time.monotonic()
            handler_mod.request_upload_shutdown()
            await asyncio.to_thread(t.join, 2.0)
            self.assertFalse(t.is_alive())
            self.assertLess(time.monotonic() - t0, 1.5)
            self.assertEqual(errors, [])
            mock_upload.assert_not_called()
            mock_uploaded.assert_not_called()
            self.assertEqual(app_mod.context['url_upload_count'][url], 0)
            self.assertEqual(handler_mod._upload_delay_events, {})

            # 已处于停机标记时，后续进入 process_upload 直接跳过
            handler_mod.process_upload(Event(handler_mod.UPLOAD, ({'name': name, 'url': url, 'title': 't'},)))
            mock_upload.assert_not_called()

        # 验证 __main__.main 停机清理顺序，且 remove_signal_handler 位于最后
        handler_mod.reset_upload_shutdown()
        order = []
        import biliup.common.util as util_mod
        import biliup.common.youtube_tools as yt_tools
        import biliup.engine.download as download_mod

        class _OrderedDetector:
            def __init__(self, *_a, **_kw):
                self.task = None

            async def astart(self):
                self.task = asyncio.create_task(asyncio.sleep(0.02))
                try:
                    await self.task
                except asyncio.CancelledError:
                    pass

            def stop(self):
                order.append('detector_stop')
                if self.task is not None and not self.task.done():
                    self.task.cancel()

        fake_task = asyncio.create_task(asyncio.sleep(10))
        app_mod.context['PluginInfo'] = SimpleNamespace(coroutines={'dummy': fake_task})
        fake_em = MagicMock()
        fake_em.stop.side_effect = lambda wait=False: order.append(f'em_stop:{wait}')

        fake_runner = MagicMock()
        async def _fake_runner_cleanup():
            order.append('runner_cleanup')
        fake_runner.cleanup = _fake_runner_cleanup

        async def _fake_service(_args):
            return fake_runner

        loop = asyncio.get_running_loop()
        orig_add = loop.add_signal_handler
        orig_remove = loop.remove_signal_handler
        fake_sig_registry = {}

        def _fake_add(sig, cb):
            fake_sig_registry[sig] = cb

        def _fake_remove(sig):
            order.append('remove_signal_handler')
            fake_sig_registry.pop(sig, None)

        orig_client = util_mod.client
        fake_client = MagicMock()
        async def _fake_aclose():
            order.append('util_aclose')
        fake_client.aclose = _fake_aclose

        with patch.object(app_mod, 'event_manager', fake_em), \
                patch.object(web_mod, 'service', _fake_service), \
                patch.object(main_mod, 'AutoReload', _OrderedDetector), \
                patch.object(main_mod.shutil, 'rmtree'), \
                patch.object(download_mod, 'recover_stale_mesio_tmp'), \
                patch.object(download_mod, 'stop_all_active_downloads', side_effect=lambda **_kw: order.append('stop_downloads') or 0), \
                patch.object(handler_mod, 'request_upload_shutdown', side_effect=lambda: order.append('request_upload_shutdown')), \
                patch.object(util_mod, 'client', fake_client), \
                patch.object(yt_tools, 'activate_yt_dlp_override'), \
                patch.object(yt_tools, '_cleanup_managed_processes', side_effect=lambda: order.append('yt_cleanup')), \
                patch.object(loop, 'add_signal_handler', _fake_add), \
                patch.object(loop, 'remove_signal_handler', _fake_remove):
            try:
                await main_mod.main(SimpleNamespace(no_http=False))
            finally:
                loop.add_signal_handler = orig_add
                loop.remove_signal_handler = orig_remove
                util_mod.client = orig_client
                if not fake_task.done():
                    fake_task.cancel()

        self.assertTrue(fake_task.cancelled())
        self.assertIn('stop_downloads', order)
        self.assertIn('request_upload_shutdown', order)
        self.assertIn('em_stop:False', order)
        self.assertIn('runner_cleanup', order)
        self.assertIn('util_aclose', order)
        self.assertIn('yt_cleanup', order)
        self.assertEqual(order[-1], 'remove_signal_handler')
        self.assertLess(order.index('request_upload_shutdown'), order.index('stop_downloads'))
        self.assertLess(order.index('stop_downloads'), order.index('em_stop:False'))
        self.assertLess(order.index('request_upload_shutdown'), order.index('em_stop:False'))

        # reset_upload_shutdown also clears _pending_soft_upload_urls
        handler_mod._mark_pending_soft_upload('https://example.test/stale-soft')
        self.assertIn('https://example.test/stale-soft', handler_mod._pending_soft_upload_urls)
        handler_mod.reset_upload_shutdown()
        self.assertEqual(len(handler_mod._pending_soft_upload_urls), 0)
        self.assertLess(order.index('em_stop:False'), order.index('runner_cleanup'))
        self.assertLess(order.index('runner_cleanup'), order.index('util_aclose'))
        self.assertLess(order.index('util_aclose'), order.index('yt_cleanup'))
        self.assertLess(order.index('yt_cleanup'), order.index('remove_signal_handler'))

    async def test_configuration_and_streamers_validation(self):
        app = web_mod.create_app(password=None, static_dir=self._tmpdir.name)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)

        with self._TestSession() as db:
            db.add(Configuration(key='config', value='{"delay": 0}'))
            db.commit()

        fake_pi = MagicMock()
        fake_pi.url_status = {}
        app_mod.context['PluginInfo'] = fake_pi

        with patch.object(web_mod, 'SessionLocal', self._TestSession):
            # 1. PUT /v1/configuration 非法 JSON / 非对象 / 非法字段 -> 400
            self.assertEqual((await client.put('/v1/configuration', data=b'{bad-json')).status, 400)
            self.assertEqual((await client.put('/v1/configuration', json=['not-dict'])).status, 400)
            for bad_cfg in [
                {'file_size': -999},
                {'file_size': True},
                {'file_size': 'abc'},
                {'file_size': 1.5},
                {'segment_time': 'not-a-time'},
                {'segment_time': '01:60:00'},
                {'segment_time': '00:00:00'},
                {'segment_time': 0},
                {'segment_time': False},
                {'pool1_size': 0},
                {'pool2_size': -1},
                {'pool1_size': True},
                {'event_loop_interval': -1},
                {'delay': -5},
                {'delay': True},
                {'disk_stop_threshold_gb': -0.5},
                {'disk_upload_threshold_gb': False},
                {'filename_prefix': '../../evil:name*?|<>'},
                {'filename_prefix': 'bad\nline'},
                {'filename_prefix': '   '},
            ]:
                resp = await client.put('/v1/configuration', json=bad_cfg)
                self.assertEqual(resp.status, 400, f'Expected 400 for {bad_cfg}')

            # 合法 /v1/configuration 参数（含空字符串清除可选值与合法模板占位符） -> 200
            ok_cfg = await client.put('/v1/configuration', json={
                'file_size': 2621440000,
                'segment_time': '01:00:00',
                'pool1_size': 3,
                'pool2_size': 3,
                'event_loop_interval': 30,
                'delay': 0,
                'disk_stop_threshold_gb': 1.5,
                'disk_upload_threshold_gb': 0,
                'filename_prefix': '{streamer}_{title}_%Y-%m-%dT%H_%M_%S',
            })
            self.assertEqual(ok_cfg.status, 200)
            ok_cfg_sec = await client.put('/v1/configuration', json={
                'file_size': '2048',
                'pool1_size': '4',
                'segment_time': '120',
                'stream_read_timeout': '25',
                'stream_stall_timeout': '0',
                'filename_prefix': '',
            })
            self.assertEqual(ok_cfg_sec.status, 200)
            saved_cfg = await (await client.get('/v1/configuration')).json()
            self.assertEqual(saved_cfg['file_size'], 2048)
            self.assertEqual(saved_cfg['pool1_size'], 4)
            self.assertEqual(saved_cfg['segment_time'], '00:02:00')
            self.assertEqual(saved_cfg['stream_read_timeout'], 25)
            self.assertEqual(saved_cfg['stream_stall_timeout'], 0)

            for bad_timeout in [
                {'stream_read_timeout': 0},
                {'stream_read_timeout': -5},
                {'stream_read_timeout': 0.5},
                {'stream_read_timeout': '0.5'},
                {'stream_read_timeout': 'inf'},
                {'stream_read_timeout': True},
                {'stream_stall_timeout': -1},
                {'stream_stall_timeout': 'nan'},
                {'stream_stall_timeout': False},
                {'file_size': '1' * 4301},
                {'pool1_size': '1' * 4301},
                {'segment_time': '1' * 4301},
                {'segment_time': ('1' * 4301) + ':00:00'},
                {'stream_stall_timeout': '1' * 4301},
            ]:
                r_bad = await client.put('/v1/configuration', json=bad_timeout)
                self.assertEqual(r_bad.status, 400, f'Expected 400 for {bad_timeout}')

            # 2. POST /v1/streamers 校验
            for bad_streamer in [
                {'remark': '../../evil:name*?|<>', 'url': 'https://live.bilibili.com/101'},
                {'remark': 'bad/slash', 'url': 'https://live.bilibili.com/101'},
                {'remark': 'bad\\back', 'url': 'https://live.bilibili.com/101'},
                {'remark': 'bad\nctrl', 'url': 'https://live.bilibili.com/101'},
                {'remark': '主播正常', 'url': ''},
                {'remark': '主播正常', 'url': 'ftp://live.bilibili.com/101'},
                {'remark': '主播正常', 'url': 'not-a-url'},
                {'remark': '主播正常', 'url': 'http://'},
                {'remark': '主播正常', 'url': 'http://example.com:99999/live'},
                {'remark': '主播正常', 'url': 'http://[::1/live'},
                {'remark': '主播正常', 'url': 'https://live.bilibili.com/101', 'filename_prefix': '../../evil:name*?|<>'},
                {'remark': '主播正常', 'url': 'https://live.bilibili.com/101', 'override': 'not-dict'},
                {'remark': '主播正常', 'url': 'https://live.bilibili.com/101', 'override': {'file_size': -10}},
                {'remark': '主播正常', 'url': 'https://live.bilibili.com/101', 'override': {'segment_time': 'not-a-time'}},
                {'remark': '主播正常', 'url': 'https://live.bilibili.com/101', 'override': {'stream_read_timeout': 0}},
                {'remark': '主播正常', 'url': 'https://live.bilibili.com/101', 'override': {'stream_read_timeout': 0.5}},
                {'remark': '主播正常', 'url': 'https://live.bilibili.com/101', 'override': {'file_size': '1' * 4301}},
                {'remark': '主播正常', 'url': 'https://live.bilibili.com/101', 'override': {'stream_stall_timeout': -2}},
                {'remark': '主播正常', 'url': 'https://live.bilibili.com/101', 'override': {'filename_prefix': '../bad:name'}},
            ]:
                resp = await client.post('/v1/streamers', json=bad_streamer)
                self.assertEqual(resp.status, 400, f'Expected 400 for POST /v1/streamers {bad_streamer}')

            ok_post = await client.post('/v1/streamers', json={
                'remark': '合法主播_01',
                'url': 'https://live.bilibili.com/101',
                'filename_prefix': '{streamer}_{title}_%Y-%m-%dT%H_%M_%S',
                'override': {
                    'file_size': 1024,
                    'segment_time': '00:30:00',
                    'filename_prefix': '{streamer}_{title}_%Y-%m-%dT%H_%M_%S',
                },
            })
            self.assertEqual(ok_post.status, 200)
            streamer_id = (await ok_post.json())['id']

            # 3. PUT /v1/streamers 校验：拒绝非法，放行合法模板
            bad_put = await client.put('/v1/streamers', json={
                'id': streamer_id,
                'remark': '合法主播_01',
                'url': 'https://live.bilibili.com/101',
                'filename_prefix': '../../evil:name*?|<>',
            })
            self.assertEqual(bad_put.status, 400)

            bad_put_url = await client.put('/v1/streamers', json={
                'id': streamer_id,
                'remark': '合法主播_01',
                'url': 'javascript:alert(1)',
            })
            self.assertEqual(bad_put_url.status, 400)

            ok_put = await client.put('/v1/streamers', json={
                'id': streamer_id,
                'remark': '合法主播_01',
                'url': 'https://live.bilibili.com/101',
                'filename_prefix': '{streamer}_{title}_%Y-%m-%dT%H_%M_%S',
            })
            self.assertEqual(ok_put.status, 200)

            # 4. 历史遗留含特殊字符的备注，未修改备注时 PUT 允许编辑其他字段，修改为新非法备注仍拦截
            with self._TestSession() as db:
                legacy = LiveStreamers(remark='legacy:主播/old', url='https://live.bilibili.com/202')
                db.add(legacy)
                db.commit()
                legacy_id = legacy.id

            ok_legacy = await client.put('/v1/streamers', json={
                'id': legacy_id,
                'remark': 'legacy:主播/old',
                'url': 'https://live.bilibili.com/202',
                'format': 'flv',
            })
            self.assertEqual(ok_legacy.status, 200)

            bad_legacy_rename = await client.put('/v1/streamers', json={
                'id': legacy_id,
                'remark': 'new:bad/name',
                'url': 'https://live.bilibili.com/202',
            })
            self.assertEqual(bad_legacy_rename.status, 400)

            # 5. 数据库历史 override（如 segment_time=3600 / "3600"、file_size="1024"）仅改备注保存时，
            # 归一化后等价，不应误判变更而触发 stop_active_download
            with self._TestSession() as db:
                legacy_ov = LiveStreamers(
                    remark='历史分段主播',
                    url='https://live.bilibili.com/303',
                    override={
                        'segment_time': 3600,
                        'file_size': '1024',
                        'stream_read_timeout': '30',
                        'stream_stall_timeout': '60',
                    },
                )
                db.add(legacy_ov)
                db.commit()
                legacy_ov_id = legacy_ov.id

            with patch('biliup.downloader.stop_active_download') as mock_stop_legacy:
                r_same_int = await client.put('/v1/streamers', json={
                    'id': legacy_ov_id,
                    'remark': '历史分段主播_改名1',
                    'url': 'https://live.bilibili.com/303',
                    'override': {
                        'segment_time': 3600,
                        'file_size': '1024',
                        'stream_read_timeout': 30,
                        'stream_stall_timeout': 60,
                    },
                })
                self.assertEqual(r_same_int.status, 200)
                mock_stop_legacy.assert_not_called()

                # 把数据库重新写成字符串秒 "3600" 再验证等价归一化
                with self._TestSession() as db:
                    rec = db.get(LiveStreamers, legacy_ov_id)
                    rec.override = {'segment_time': '3600'}
                    db.commit()

                r_same_str = await client.put('/v1/streamers', json={
                    'id': legacy_ov_id,
                    'remark': '历史分段主播_改名2',
                    'url': 'https://live.bilibili.com/303',
                    'override': {'segment_time': '01:00:00'},
                })
                self.assertEqual(r_same_str.status, 200)
                mock_stop_legacy.assert_not_called()

                # 真正改变 segment_time 时仍触发 stop_active_download
                r_changed = await client.put('/v1/streamers', json={
                    'id': legacy_ov_id,
                    'remark': '历史分段主播_改名2',
                    'url': 'https://live.bilibili.com/303',
                    'override': {'segment_time': 1800},
                })
                self.assertEqual(r_changed.status, 200)
                mock_stop_legacy.assert_called_once_with('https://live.bilibili.com/303')

                # 历史库中含超长非法 override.file_size 时，PUT 修复为合法值不应 500
                with self._TestSession() as db:
                    rec = db.get(LiveStreamers, legacy_ov_id)
                    rec.override = {'file_size': '1' * 4301}
                    db.commit()

                r_repair = await client.put('/v1/streamers', json={
                    'id': legacy_ov_id,
                    'remark': '历史分段主播_改名2',
                    'url': 'https://live.bilibili.com/303',
                    'override': {'file_size': 1024},
                })
                self.assertEqual(r_repair.status, 200)

            # 6. PUT 异步停录期间被并发 DELETE 时，不应将已删除主播重新加回 PluginInfo
            fake_pi.add.reset_mock()

            def _delete_during_stop(_url):
                with self._TestSession() as db:
                    rec = db.get(LiveStreamers, legacy_id)
                    if rec is not None:
                        db.delete(rec)
                        db.commit()
                return True

            with patch('biliup.downloader.stop_active_download', side_effect=_delete_during_stop):
                r_race = await client.put('/v1/streamers', json={
                    'id': legacy_id,
                    'remark': 'legacy:主播/old',
                    'url': 'https://live.bilibili.com/203',
                })
                self.assertEqual(r_race.status, 200)
            fake_pi.add.assert_not_called()

    async def test_post_dump_boundary_and_symlink_protection(self):
        import biliup.config as config_mod

        app = web_mod.create_app(password=None, static_dir=self._tmpdir.name)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)

        config.data['lines'] = 'tx'
        with self._TestSession() as db:
            db.add(Configuration(key='config', value=json.dumps({'lines': 'tx'})))
            db.commit()

        outside_dir = tempfile.TemporaryDirectory()
        self.addCleanup(outside_dir.cleanup)
        outside_toml = os.path.join(outside_dir.name, 'outside.toml')
        symlink_name = 'escape_link.toml'
        used_real_symlink = False
        try:
            os.symlink(outside_toml, symlink_name)
            used_real_symlink = True
        except OSError:
            used_real_symlink = False

        with patch.object(web_mod, 'SessionLocal', self._TestSession):
            # 缺参 / 非法格式 / 非法扩展名 -> 400
            self.assertEqual((await client.post('/v1/dump', data=b'{bad')).status, 400)
            self.assertEqual((await client.post('/v1/dump', json=['x'])).status, 400)
            self.assertEqual((await client.post('/v1/dump', json={})).status, 400)
            for bad_path in [
                None, 123, '', '   ', 'a\nb.toml', 'backup.txt', '.toml', 'config.py',
                'config.toml/', 'config.toml\\',
                ('a/' * 35) + 'deep.toml',
                'x' * 520 + '.toml',
                '测' * 100 + '.toml',
                '测' * 80 + '.toml',
                ('/'.join(['测' * 40] * 5)) + '/a.toml',
            ]:
                resp = await client.post('/v1/dump', json={'path': bad_path})
                self.assertEqual(resp.status, 400, f'Expected 400 for dump path={bad_path!r}')

            # 孤立代理项（lone surrogate）经 JSON 解码传入 /v1/dump 应返回 400 而非 500
            with self.assertRaises(config_mod.DumpPathError) as surrogate_ctx:
                config_mod.resolve_safe_dump_path('\ud800.toml')
            self.assertEqual(surrogate_ctx.exception.status_code, 400)

            resp_surrogate = await client.post(
                '/v1/dump',
                data=b'{"path": "\\ud800.toml"}',
                headers={'Content-Type': 'application/json'},
            )
            self.assertEqual(resp_surrogate.status, 400)

            # config.dump 抛出 OS 级 ENAMETOOLONG 时映射为 HTTP 400 而非 500
            with patch.object(config, 'dump', side_effect=OSError(errno.ENAMETOOLONG, 'File name too long')):
                resp_long = await client.post('/v1/dump', json={'path': 'ok_name.toml'})
                self.assertEqual(resp_long.status, 400)

            # 越界 / 穿越 / 绝对路径 -> 400/403
            for traversal_path in [
                '../evil.toml',
                'sub/../../evil.toml',
                '..\\evil.toml',
                '/etc/evil.toml',
                'C:\\evil.toml',
            ]:
                resp = await client.post('/v1/dump', json={'path': traversal_path})
                self.assertIn(resp.status, (400, 403), f'Expected 400/403 for {traversal_path!r}')

            # 符号链接逃逸 -> 400/403
            if used_real_symlink:
                sym_resp = await client.post('/v1/dump', json={'path': symlink_name})
                self.assertIn(sym_resp.status, (400, 403))
            else:
                with patch.object(
                    config_mod.os.path,
                    'islink',
                    side_effect=lambda p: str(p).replace('\\', '/') == symlink_name,
                ):
                    sym_resp = await client.post('/v1/dump', json={'path': symlink_name})
                    self.assertIn(sym_resp.status, (400, 403))

            # 合法 backup.toml -> 200 且落盘；同秒重复导出不覆盖既有备份，且扩展名决定格式
            config.data['yaml'] = True
            ok_resp = await client.post('/v1/dump', json={'path': 'backup.toml'})
            self.assertEqual(ok_resp.status, 200)
            self.assertEqual(await ok_resp.json(), {'path': 'backup.toml'})
            backup_toml = os.path.join(self._tmpdir.name, 'backup.toml')
            self.assertTrue(os.path.isfile(backup_toml))
            with open(backup_toml, 'rb') as f:
                parsed_toml = config_mod.tomllib.load(f)
            self.assertEqual(parsed_toml.get('lines'), 'tx')

            # 同秒连续导出两次，验证冲突后缀 .1 避免覆盖已有备份
            class _FrozenDatetime:
                @classmethod
                def now(cls):
                    return SimpleNamespace(strftime=lambda _fmt: '20261211120000')

            with patch('datetime.datetime', _FrozenDatetime):
                r2 = await client.post('/v1/dump', json={'path': 'backup.toml'})
                r3 = await client.post('/v1/dump', json={'path': 'backup.toml'})
            self.assertEqual(r2.status, 200)
            self.assertEqual(r3.status, 200)
            self.assertTrue(os.path.isfile(os.path.join(self._tmpdir.name, 'backup.toml.backup.20261211120000')))
            self.assertTrue(os.path.isfile(os.path.join(self._tmpdir.name, 'backup.toml.backup.20261211120000.1')))

        # 直接调用 config.dump 也受边界保护
        with self.assertRaises(ValueError):
            config.dump('../outside_direct.toml')
        with self.assertRaises(ValueError):
            config.dump('/tmp/outside_direct.toml')

    async def test_pre_archive_no_account_returns_400_and_api_404_preserved(self):
        app = web_mod.create_app(password=None, static_dir=self._tmpdir.name)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)

        with patch.object(web_mod, 'SessionLocal', self._TestSession):
            # 1. 无任何 bilibili-cookies 记录 -> 400 NO_ACCOUNT
            resp_empty = await client.get('/bili/archive/pre')
            self.assertEqual(resp_empty.status, 400)
            body_empty = await resp_empty.json()
            self.assertEqual(body_empty['code'], 'NO_ACCOUNT')
            self.assertEqual(body_empty['data'], {'typelist': []})

            # 2. 已登记账号但 Cookie 缺失/失效 -> 422 INVALID_COOKIE
            missing_cookie = os.path.join(self._tmpdir.name, 'missing_cookie.json')
            with self._TestSession() as db:
                db.add(Configuration(key='bilibili-cookies', value=missing_cookie))
                db.commit()
            resp_invalid = await client.get('/bili/archive/pre')
            self.assertEqual(resp_invalid.status, 422)
            body_invalid = await resp_invalid.json()
            self.assertEqual(body_invalid['code'], 'INVALID_COOKIE')

            # 3. 真正未预期异常 -> 500
            with patch.object(web_mod, '_fetch_pre_archive', side_effect=RuntimeError('boom')):
                resp_err = await client.get('/bili/archive/pre')
                self.assertEqual(resp_err.status, 500)

            # 4. API 404 不被 handle_404 覆写成 404.html，保留原文本；非 API 404 正常走 handle_404
            resp_api_404 = await client.delete('/v1/streamers/99999')
            self.assertEqual(resp_api_404.status, 404)
            api_404_text = await resp_api_404.text()
            self.assertEqual(api_404_text, 'Streamer not found')
            self.assertNotIn('<html', api_404_text.lower())

            with patch.object(web_mod, 'handle_404', new=AsyncMock(return_value=web.Response(status=404, text='custom-404-html'))) as m404:
                app2 = web.Application()

                async def _ui_not_found(_req):
                    raise web.HTTPNotFound(text='hidden ui 404')

                async def _api_not_found(_req):
                    raise web.HTTPNotFound(text='API custom error')

                app2.router.add_get('/ui-missing-page', _ui_not_found)
                app2.router.add_get('/v1/api-missing', _api_not_found)
                web_mod.setup_middlewares(app2)

                async with TestClient(TestServer(app2)) as cli2:
                    ui_404 = await cli2.get('/ui-missing-page')
                    self.assertEqual(ui_404.status, 404)
                    self.assertEqual(await ui_404.text(), 'custom-404-html')
                    m404.assert_awaited_once()

                    api_404_2 = await cli2.get('/v1/api-missing')
                    self.assertEqual(api_404_2.status, 404)
                    self.assertEqual(await api_404_2.text(), 'API custom error')


if __name__ == '__main__':
    unittest.main()
