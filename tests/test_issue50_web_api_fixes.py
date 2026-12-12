import asyncio
import copy
import json
import os
import tempfile
import threading
import types
import unittest
from unittest.mock import MagicMock, patch

import requests
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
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
        import biliup.web as web_mod
        from biliup.database.models import BaseModel, Configuration, UploadStreamers
        return web_mod, BaseModel, Configuration, UploadStreamers
    finally:
        asyncio.get_running_loop = orig_get_running_loop
        temp_loop.close()


web_mod, BaseModel, Configuration, UploadStreamers = _bootstrap_modules()


def _write_valid_cookie(path: str, sessdata: str = 'valid_sess'):
    payload = {
        'cookie_info': {
            'cookies': [
                {'name': 'SESSDATA', 'value': sessdata},
                {'name': 'bili_jct', 'value': 'csrf_token'},
            ]
        }
    }
    with open(path, 'w', encoding='utf-8') as fh:
        json.dump(payload, fh)


class TestIssue50WebApiFixes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._orig_cwd = os.getcwd()
        self._orig_config_data = copy.deepcopy(config.data)
        self._tmpdir = tempfile.TemporaryDirectory()
        self._outside_dir = tempfile.TemporaryDirectory()
        os.chdir(self._tmpdir.name)

        db_path = os.path.join(self._tmpdir.name, 'issue50.sqlite3')
        self._engine = create_engine(f'sqlite:///{db_path}')
        BaseModel.metadata.create_all(self._engine)
        self._TestSession = sessionmaker(bind=self._engine)

        self.app = web.Application()
        self.app.add_routes(web_mod.routes)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def asyncTearDown(self):
        os.chdir(self._orig_cwd)
        self._engine.dispose()
        self._tmpdir.cleanup()
        self._outside_dir.cleanup()
        config.data.clear()
        config.data.update(self._orig_config_data)

    # ------------------------------------------------------------------
    # 1. POST /v1/uploads 文件路径边界校验
    # ------------------------------------------------------------------

    async def test_uploads_rejects_traversal_and_outside_paths_without_starting_thread(self):
        called = threading.Event()

        def _fake_uploader(*args, **kwargs):
            called.set()

        forbidden_paths = [
            '../evil.flv',
            '..\\evil.flv',
            'sub/../../evil.flv',
            '/etc/passwd',
            'C:\\evil.flv',
            'C:evil.flv',
            '\\\\server\\share\\evil.flv',
        ]
        with patch('biliup.uploader.biliup_uploader', side_effect=_fake_uploader) as mock_uploader:
            for bad_path in forbidden_paths:
                resp = await self.client.post(
                    '/v1/uploads',
                    json={'files': [bad_path], 'params': {'template_name': 'tpl'}},
                )
                self.assertEqual(resp.status, 403, f'expected 403 for {bad_path!r}')

            # 混合列表：前一项合法，后一项越界 -> 整体拒绝，不得启动后台线程
            resp_mix = await self.client.post(
                '/v1/uploads',
                json={'files': ['ok.mp4', '../escape.mp4'], 'params': {'template_name': 'tpl'}},
            )
            self.assertEqual(resp_mix.status, 403)
            self.assertFalse(called.is_set())
            self.assertEqual(mock_uploader.call_count, 0)

    async def test_uploads_rejects_symlink_escape(self):
        outside_file = os.path.join(self._outside_dir.name, 'secret.flv')
        with open(outside_file, 'wb') as fh:
            fh.write(b'secret')
        link_path = os.path.join(self._tmpdir.name, 'escape_link.flv')

        with patch('biliup.uploader.biliup_uploader') as mock_uploader:
            symlink_created = False
            try:
                os.symlink(outside_file, link_path)
                symlink_created = True
            except OSError:
                symlink_created = False

            if symlink_created:
                resp = await self.client.post(
                    '/v1/uploads',
                    json={'files': ['escape_link.flv'], 'params': {'template_name': 'tpl'}},
                )
                self.assertEqual(resp.status, 403)
            else:
                # Windows 非管理员环境无权限创建符号链接时，通过模拟 os.path.islink 验证拦截逻辑
                with patch('biliup.config.os.path.islink', return_value=True):
                    resp = await self.client.post(
                        '/v1/uploads',
                        json={'files': ['escape_link.flv'], 'params': {'template_name': 'tpl'}},
                    )
                    self.assertEqual(resp.status, 403)
            self.assertEqual(mock_uploader.call_count, 0)

    async def test_uploads_rejects_malformed_paths_with_400(self):
        bad_inputs = [
            123,
            '',
            '   ',
            ' leading.mp4',
            'trailing.mp4 ',
            'bad\nname.mp4',
            'bad\x00name.mp4',
            '.',
            'sub/',
            'sub\\',
            'a' * 520 + '.mp4',
            '/'.join(['d'] * 35) + '/v.mp4',
        ]
        with patch('biliup.uploader.biliup_uploader') as mock_uploader:
            for bad in bad_inputs:
                resp = await self.client.post(
                    '/v1/uploads',
                    json={'files': [bad], 'params': {'template_name': 'tpl'}},
                )
                self.assertEqual(resp.status, 400, f'expected 400 for {bad!r}')

            # 孤立代理项（lone surrogate）经 JSON \uXXXX 解码后触发 UnicodeEncodeError -> 400
            raw_surrogate = b'{"files": ["\\ud800.mp4"], "params": {"template_name": "tpl"}}'
            resp_surrogate = await self.client.post(
                '/v1/uploads',
                data=raw_surrogate,
                headers={'Content-Type': 'application/json'},
            )
            self.assertEqual(resp_surrogate.status, 400)
            self.assertEqual(mock_uploader.call_count, 0)

    async def test_uploads_accepts_valid_relative_paths(self):
        captured = {}
        done = threading.Event()

        def _fake_uploader(files, params):
            captured['files'] = files
            captured['params'] = params
            done.set()

        with patch('biliup.uploader.biliup_uploader', side_effect=_fake_uploader):
            resp = await self.client.post(
                '/v1/uploads',
                json={
                    'files': ['a.mp4', 'sub/clip.flv', 'TEST_UPPER.MP4'],
                    'params': {'template_name': 'tpl1'},
                },
            )
            self.assertEqual(resp.status, 200)
            self.assertEqual(await resp.json(), {'status': 'ok'})
            self.assertTrue(await asyncio.to_thread(done.wait, 5.0))
        self.assertEqual(captured['files'], ['a.mp4', 'sub/clip.flv', 'TEST_UPPER.MP4'])
        self.assertEqual(captured['params']['name'], 'tpl1')

    # ------------------------------------------------------------------
    # 2. POST / PUT /v1/upload/streamers 前置参数校验
    # ------------------------------------------------------------------

    async def test_upload_streamers_post_and_put_validation(self):
        with patch.object(web_mod, 'SessionLocal', self._TestSession):
            # 非法 JSON / 非 dict -> 400
            for method in ('post', 'put'):
                req = getattr(self.client, method)
                r_bad_json = await req(
                    '/v1/upload/streamers',
                    data=b'{bad json',
                    headers={'Content-Type': 'application/json'},
                )
                self.assertEqual(r_bad_json.status, 400)
                r_not_dict = await req('/v1/upload/streamers', json=['not-a-dict'])
                self.assertEqual(r_not_dict.status, 400)

            # 新建缺少必填字段或非法类型 -> 400
            invalid_create_payloads = [
                {'template_name': 'tpl_missing_tags'},
                {'template_name': 'tpl_null_tags', 'tags': None},
                {'template_name': 'tpl_str_tags', 'tags': 'not-a-list'},
                {'template_name': 'tpl_int_elem', 'tags': [123]},
                {'tags': ['a']},
                {'template_name': None, 'tags': ['a']},
                {'template_name': '', 'tags': ['a']},
                {'template_name': '   ', 'tags': ['a']},
            ]
            for payload in invalid_create_payloads:
                resp = await self.client.post('/v1/upload/streamers', json=payload)
                self.assertEqual(resp.status, 400, f'expected 400 for {payload!r}')

            # 合法新建：允许空列表 tags: [] 与非空列表 tags: ['tag1']
            r_ok_empty = await self.client.post(
                '/v1/upload/streamers',
                json={'template_name': 'tpl_empty_tags', 'tags': []},
            )
            self.assertEqual(r_ok_empty.status, 200)
            body_empty = await r_ok_empty.json()
            self.assertEqual(body_empty['template_name'], 'tpl_empty_tags')
            self.assertEqual(body_empty['tags'], [])

            r_ok = await self.client.post(
                '/v1/upload/streamers',
                json={'template_name': 'tpl_with_tags', 'tags': ['tag1']},
            )
            self.assertEqual(r_ok.status, 200)
            created = await r_ok.json()
            record_id = created['id']
            self.assertEqual(created['tags'], ['tag1'])

            # 不存在的 id 在 POST / PUT 上仍返回 404
            r_nf_post = await self.client.post(
                '/v1/upload/streamers',
                json={'id': 9999, 'template_name': 't', 'tags': ['a']},
            )
            self.assertEqual(r_nf_post.status, 404)
            r_nf_put = await self.client.put(
                '/v1/upload/streamers',
                json={'id': 9999, 'template_name': 't', 'tags': ['a']},
            )
            self.assertEqual(r_nf_put.status, 404)

            # 已存在的 id 传入非法 tags: null 或空 template_name -> 400
            for method in ('post', 'put'):
                req = getattr(self.client, method)
                r_bad_tags = await req('/v1/upload/streamers', json={'id': record_id, 'tags': None})
                self.assertEqual(r_bad_tags.status, 400)
                r_bad_name = await req('/v1/upload/streamers', json={'id': record_id, 'template_name': ''})
                self.assertEqual(r_bad_name.status, 400)

            # 局部更新非必填字段 -> 200 且保留原有 template_name 与 tags
            r_partial = await self.client.put(
                '/v1/upload/streamers',
                json={'id': record_id, 'title': '新标题'},
            )
            self.assertEqual(r_partial.status, 200)
            updated = await r_partial.json()
            self.assertEqual(updated['title'], '新标题')
            self.assertEqual(updated['template_name'], 'tpl_with_tags')
            self.assertEqual(updated['tags'], ['tag1'])

            # 数据库 IntegrityError 兜底 -> 400 而非 500
            fake_db = MagicMock()
            fake_db.commit.side_effect = IntegrityError('INSERT', {}, Exception('NOT NULL constraint failed'))
            fake_cm = MagicMock()
            fake_cm.__enter__.return_value = fake_db
            fake_cm.__exit__.return_value = False
            with patch.object(web_mod, 'SessionLocal', return_value=fake_cm):
                r_integrity = await self.client.post(
                    '/v1/upload/streamers',
                    json={'template_name': 'tpl_err', 'tags': ['a']},
                )
                self.assertEqual(r_integrity.status, 400)
                fake_db.rollback.assert_called_once()

    # ------------------------------------------------------------------
    # 3. GET /bili/seasons 空/损坏/失效 Cookie -> 422
    # ------------------------------------------------------------------

    def _register_cookie(self, path: str):
        with self._TestSession() as db:
            db.add(Configuration(key='bilibili-cookies', value=path))
            db.commit()

    async def test_seasons_unusable_and_expired_cookies_return_422(self):
        missing_path = os.path.join(self._tmpdir.name, 'missing.json')
        empty_file_path = os.path.join(self._tmpdir.name, 'empty.json')
        bad_json_path = os.path.join(self._tmpdir.name, 'bad_json.json')
        no_cookie_info_path = os.path.join(self._tmpdir.name, 'no_info.json')
        empty_cookies_list_path = os.path.join(self._tmpdir.name, 'empty_list.json')
        valid_path = os.path.join(self._tmpdir.name, 'valid.json')

        with open(empty_file_path, 'w', encoding='utf-8') as fh:
            fh.write('')
        with open(bad_json_path, 'w', encoding='utf-8') as fh:
            fh.write('{not valid json')
        with open(no_cookie_info_path, 'w', encoding='utf-8') as fh:
            json.dump({'other': 1}, fh)
        with open(empty_cookies_list_path, 'w', encoding='utf-8') as fh:
            json.dump({'cookie_info': {'cookies': []}}, fh)
        _write_valid_cookie(valid_path)

        for p in (
            missing_path,
            empty_file_path,
            bad_json_path,
            no_cookie_info_path,
            empty_cookies_list_path,
            valid_path,
        ):
            self._register_cookie(p)

        with patch.object(web_mod, 'SessionLocal', self._TestSession):
            # 1) 文件不存在 / 空文件 / 非法 JSON / 缺 cookie_info / cookies: [] -> 422 INVALID_COOKIE
            for p in (
                missing_path,
                empty_file_path,
                bad_json_path,
                no_cookie_info_path,
                empty_cookies_list_path,
            ):
                resp = await self.client.get('/bili/seasons', params={'user': p})
                self.assertEqual(resp.status, 422, f'expected 422 for {p}')
                body = await resp.json()
                self.assertEqual(body['status'], 422)
                self.assertEqual(body['code'], 'INVALID_COOKIE')

            # 2) 上游 list_seasons() 报未登录 (-101) / csrf 失效 (-111) -> 422 INVALID_COOKIE
            for err_payload in (
                {'code': -101, 'message': '账号未登录'},
                {'code': -111, 'message': 'csrf 校验失败'},
            ):
                fake_bili = MagicMock()
                fake_bili.__enter__.return_value = fake_bili
                fake_bili.__exit__.return_value = False
                fake_bili._BiliBili__session = types.SimpleNamespace(
                    cookies=requests.cookies.RequestsCookieJar()
                )
                fake_bili.list_seasons.side_effect = Exception(err_payload)
                with patch.object(web_mod, 'BiliBili', return_value=fake_bili):
                    resp = await self.client.get('/bili/seasons', params={'user': valid_path})
                    self.assertEqual(resp.status, 422)
                    body = await resp.json()
                    self.assertEqual(body['code'], 'INVALID_COOKIE')

            # 3) 上游 list_seasons() 返回 None 或缺 seasons -> 200 []
            for raw_ret in (None, {}):
                fake_bili = MagicMock()
                fake_bili.__enter__.return_value = fake_bili
                fake_bili.__exit__.return_value = False
                fake_bili._BiliBili__session = types.SimpleNamespace(
                    cookies=requests.cookies.RequestsCookieJar()
                )
                fake_bili.list_seasons.return_value = raw_ret
                with patch.object(web_mod, 'BiliBili', return_value=fake_bili):
                    resp = await self.client.get('/bili/seasons', params={'user': valid_path})
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(await resp.json(), [])

            # 4) 上游 requests.Timeout -> 保持 504
            fake_bili_timeout = MagicMock()
            fake_bili_timeout.__enter__.return_value = fake_bili_timeout
            fake_bili_timeout.__exit__.return_value = False
            fake_bili_timeout._BiliBili__session = types.SimpleNamespace(
                cookies=requests.cookies.RequestsCookieJar()
            )
            fake_bili_timeout.list_seasons.side_effect = requests.Timeout('upstream timed out')
            with patch.object(web_mod, 'BiliBili', return_value=fake_bili_timeout):
                resp_timeout = await self.client.get('/bili/seasons', params={'user': valid_path})
                self.assertEqual(resp_timeout.status, 504)

            # 5) 其他未预期异常 -> 保持 500
            fake_bili_err = MagicMock()
            fake_bili_err.__enter__.return_value = fake_bili_err
            fake_bili_err.__exit__.return_value = False
            fake_bili_err._BiliBili__session = types.SimpleNamespace(
                cookies=requests.cookies.RequestsCookieJar()
            )
            fake_bili_err.list_seasons.side_effect = RuntimeError('season api error')
            with patch.object(web_mod, 'BiliBili', return_value=fake_bili_err):
                resp_500 = await self.client.get('/bili/seasons', params={'user': valid_path})
                self.assertEqual(resp_500.status, 500)


if __name__ == '__main__':
    unittest.main()
