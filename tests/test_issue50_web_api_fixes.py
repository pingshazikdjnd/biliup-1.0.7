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

    async def test_uploads_rejects_non_media_workspace_files_with_400(self):
        sensitive_files = [
            'cookies.json',
            'config.toml',
            'data/data.sqlite3',
            'notes.txt',
            'config.yaml',
            'run.py',
        ]
        with patch('biliup.uploader.biliup_uploader') as mock_uploader:
            for fname in sensitive_files:
                resp = await self.client.post(
                    '/v1/uploads',
                    json={'files': [fname], 'params': {'template_name': 'tpl'}},
                )
                self.assertEqual(resp.status, 400, f'expected 400 for {fname!r}')
            self.assertEqual(mock_uploader.call_count, 0)

    async def test_uploads_validates_cover_path_boundaries_and_registered_absolute_paths(self):
        outside_img = os.path.join(self._outside_dir.name, 'secret.jpg')
        with open(outside_img, 'wb') as fh:
            fh.write(b'\xff\xd8\xff')
        link_cover = os.path.join(self._tmpdir.name, 'link_cover.jpg')

        # 在数据库中登记一个合法的绝对封面路径（兼容老模板如 /cover/up.jpg）
        with self._TestSession() as db:
            db.add(
                UploadStreamers(
                    template_name='tpl_registered_cover',
                    tags=['tag1'],
                    cover_path='/cover/up.jpg',
                )
            )
            db.commit()

        with patch.object(web_mod, 'SessionLocal', self._TestSession):
            with patch('biliup.uploader.biliup_uploader') as mock_uploader:
                # 非法/越界 cover_path -> 400/403 且不启动上传线程
                bad_cases = [
                    ('/etc/passwd', 400),
                    ('cookies.json', 400),
                    (123, 400),
                    ('../cover.png', 403),
                    ('/tmp/outside.jpg', 403),
                    ('/etc/cover.jpg', 403),
                ]
                for bad_cover, expected_status in bad_cases:
                    resp = await self.client.post(
                        '/v1/uploads',
                        json={
                            'files': ['ok.mp4'],
                            'params': {'template_name': 'tpl', 'cover_path': bad_cover},
                        },
                    )
                    self.assertEqual(
                        resp.status,
                        expected_status,
                        f'expected {expected_status} for cover_path={bad_cover!r}',
                    )

                # 软链逃逸 cover_path -> 403
                symlink_created = False
                try:
                    os.symlink(outside_img, link_cover)
                    symlink_created = True
                except OSError:
                    symlink_created = False

                if symlink_created:
                    resp_sym = await self.client.post(
                        '/v1/uploads',
                        json={
                            'files': ['ok.mp4'],
                            'params': {'template_name': 'tpl', 'cover_path': 'link_cover.jpg'},
                        },
                    )
                    self.assertEqual(resp_sym.status, 403)
                else:
                    with patch('biliup.config.os.path.islink', return_value=True):
                        resp_sym = await self.client.post(
                            '/v1/uploads',
                            json={
                                'files': ['ok.mp4'],
                                'params': {'template_name': 'tpl', 'cover_path': 'link_cover.jpg'},
                            },
                        )
                        self.assertEqual(resp_sym.status, 403)

                self.assertEqual(mock_uploader.call_count, 0)

            # 合法工作目录相对图片路径 & 已登记的绝对图片路径 -> 200 并正常启动上传
            for ok_cover in ('cover/thumb.jpg', '/cover/up.jpg'):
                done = threading.Event()
                captured = {}

                def _fake_uploader(files, params, _done=done, _cap=captured):
                    _cap['files'] = files
                    _cap['params'] = params
                    _done.set()

                with patch('biliup.uploader.biliup_uploader', side_effect=_fake_uploader):
                    resp_ok = await self.client.post(
                        '/v1/uploads',
                        json={
                            'files': ['ok.mp4'],
                            'params': {'template_name': 'tpl', 'cover_path': ok_cover},
                        },
                    )
                    self.assertEqual(resp_ok.status, 200, f'expected 200 for cover_path={ok_cover!r}')
                    self.assertTrue(await asyncio.to_thread(done.wait, 5.0))
                    self.assertEqual(captured['params']['cover_path'], ok_cover)

    async def test_request_json_preserves_413_payload_too_large(self):
        small_app = web.Application(client_max_size=64)
        small_app.add_routes(web_mod.routes)
        small_client = TestClient(TestServer(small_app))
        await small_client.start_server()
        try:
            big_body = json.dumps({'template_name': 'a' * 200, 'tags': []}).encode('utf-8')
            headers = {'Content-Type': 'application/json'}
            for method, path in (
                ('post', '/v1/upload/streamers'),
                ('put', '/v1/upload/streamers'),
                ('post', '/v1/uploads'),
            ):
                resp = await getattr(small_client, method)(path, data=big_body, headers=headers)
                self.assertEqual(resp.status, 413, f'expected 413 for {method.upper()} {path}')
        finally:
            await small_client.close()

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

            # 非法 id 类型/范围 -> 400（不触发 db.get 500）
            for bad_id in ({}, [], True, 0, -1, 'abc'):
                for method in ('post', 'put'):
                    req = getattr(self.client, method)
                    r_bad_id = await req(
                        '/v1/upload/streamers',
                        json={'id': bad_id, 'template_name': 't', 'tags': ['a']},
                    )
                    self.assertEqual(
                        r_bad_id.status,
                        400,
                        f'expected 400 for {method.upper()} id={bad_id!r}',
                    )

            # 可选字段非法类型（新建与更新均返回 400 而非 500）
            invalid_optional_fields = [
                {'tid': {'bad': 1}},
                {'tid': True},
                {'title': 123},
                {'credits': 'bad'},
                {'section_id': []},
                {'copyright': '1'},
                {'cover_path': ['not-a-str']},
            ]
            for extra in invalid_optional_fields:
                create_payload = {'template_name': 'tpl_opt_err', 'tags': ['a'], **extra}
                r_create = await self.client.post('/v1/upload/streamers', json=create_payload)
                self.assertEqual(r_create.status, 400, f'expected 400 on create for {extra!r}')

                update_payload = {'id': record_id, **extra}
                for method in ('post', 'put'):
                    r_upd = await getattr(self.client, method)(
                        '/v1/upload/streamers', json=update_payload
                    )
                    self.assertEqual(
                        r_upd.status,
                        400,
                        f'expected 400 on {method.upper()} update for {extra!r}',
                    )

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
        null_cookie_info_path = os.path.join(self._tmpdir.name, 'null_info.json')
        list_cookie_info_path = os.path.join(self._tmpdir.name, 'list_info.json')
        empty_cookies_list_path = os.path.join(self._tmpdir.name, 'empty_list.json')
        valid_path = os.path.join(self._tmpdir.name, 'valid.json')

        with open(empty_file_path, 'w', encoding='utf-8') as fh:
            fh.write('')
        with open(bad_json_path, 'w', encoding='utf-8') as fh:
            fh.write('{not valid json')
        with open(no_cookie_info_path, 'w', encoding='utf-8') as fh:
            json.dump({'other': 1}, fh)
        with open(null_cookie_info_path, 'w', encoding='utf-8') as fh:
            json.dump({'cookie_info': None}, fh)
        with open(list_cookie_info_path, 'w', encoding='utf-8') as fh:
            json.dump({'cookie_info': []}, fh)
        with open(empty_cookies_list_path, 'w', encoding='utf-8') as fh:
            json.dump({'cookie_info': {'cookies': []}}, fh)
        _write_valid_cookie(valid_path)

        for p in (
            missing_path,
            empty_file_path,
            bad_json_path,
            no_cookie_info_path,
            null_cookie_info_path,
            list_cookie_info_path,
            empty_cookies_list_path,
            valid_path,
        ):
            self._register_cookie(p)

        with patch.object(web_mod, 'SessionLocal', self._TestSession):
            # 1) 文件不存在 / 空文件 / 非法 JSON / 缺或非 dict cookie_info / cookies: [] -> 422 INVALID_COOKIE
            for p in (
                missing_path,
                empty_file_path,
                bad_json_path,
                no_cookie_info_path,
                null_cookie_info_path,
                list_cookie_info_path,
                empty_cookies_list_path,
            ):
                resp = await self.client.get('/bili/seasons', params={'user': p})
                self.assertEqual(resp.status, 422, f'expected 422 for {p}')
                body = await resp.json()
                self.assertEqual(body['status'], 422)
                self.assertEqual(body['code'], 'INVALID_COOKIE')

            # 2) 上游 list_seasons() 报未登录 (-101) / csrf 失效 (-111) / -403 且含未登录关键词 -> 422 INVALID_COOKIE
            for err_payload in (
                {'code': -101, 'message': '账号未登录'},
                {'code': -111, 'message': 'csrf 校验失败'},
                {'code': -403, 'message': '账号未登录'},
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

            # 2b) 上游 -403 纯权限不足（无登录/Cookie 关键词）-> 保留 500
            fake_bili_403 = MagicMock()
            fake_bili_403.__enter__.return_value = fake_bili_403
            fake_bili_403.__exit__.return_value = False
            fake_bili_403._BiliBili__session = types.SimpleNamespace(
                cookies=requests.cookies.RequestsCookieJar()
            )
            fake_bili_403.list_seasons.side_effect = Exception({'code': -403, 'message': '权限不足'})
            with patch.object(web_mod, 'BiliBili', return_value=fake_bili_403):
                resp_403 = await self.client.get('/bili/seasons', params={'user': valid_path})
                self.assertEqual(resp_403.status, 500)

            # 2c) 上游 list_seasons() 抛出 requests.exceptions.JSONDecodeError / ValueError -> 保留 500（不误判 422）
            for upstream_exc in (
                requests.exceptions.JSONDecodeError('Expecting value', '<html>502</html>', 0),
                ValueError('upstream bad json'),
            ):
                fake_bili_bad = MagicMock()
                fake_bili_bad.__enter__.return_value = fake_bili_bad
                fake_bili_bad.__exit__.return_value = False
                fake_bili_bad._BiliBili__session = types.SimpleNamespace(
                    cookies=requests.cookies.RequestsCookieJar()
                )
                fake_bili_bad.list_seasons.side_effect = upstream_exc
                with patch.object(web_mod, 'BiliBili', return_value=fake_bili_bad):
                    resp_bad = await self.client.get('/bili/seasons', params={'user': valid_path})
                    self.assertEqual(resp_bad.status, 500)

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

    async def test_pre_archive_non_dict_cookie_info_returns_422(self):
        null_info_path = os.path.join(self._tmpdir.name, 'pre_null_info.json')
        list_info_path = os.path.join(self._tmpdir.name, 'pre_list_info.json')
        with open(null_info_path, 'w', encoding='utf-8') as fh:
            json.dump({'cookie_info': None}, fh)
        with open(list_info_path, 'w', encoding='utf-8') as fh:
            json.dump({'cookie_info': []}, fh)
        self._register_cookie(null_info_path)
        self._register_cookie(list_info_path)

        with patch.object(web_mod, 'SessionLocal', self._TestSession):
            resp = await self.client.get('/bili/archive/pre')
            self.assertEqual(resp.status, 422)
            body = await resp.json()
            self.assertEqual(body['code'], 'INVALID_COOKIE')

    async def test_malformed_cookie_entries_return_422_instead_of_500(self):
        malformed_payloads = [
            ('list_name.json', {'cookie_info': {'cookies': [{'name': [], 'value': 'x'}]}}),
            ('dict_value.json', {'cookie_info': {'cookies': [{'name': 'SESSDATA', 'value': {'bad': 1}}]}}),
            ('non_dict_entry.json', {'cookie_info': {'cookies': ['not-a-dict']}}),
            ('empty_name.json', {'cookie_info': {'cookies': [{'name': '', 'value': 'x'}]}}),
        ]
        paths = []
        for fname, payload in malformed_payloads:
            p = os.path.join(self._tmpdir.name, fname)
            with open(p, 'w', encoding='utf-8') as fh:
                json.dump(payload, fh)
            # 直接调用 _load_cookies_from_file 必须抛出 ValueError 而非 TypeError
            with self.assertRaises(ValueError):
                web_mod._load_cookies_from_file(p)
            self._register_cookie(p)
            paths.append(p)

        with patch.object(web_mod, 'SessionLocal', self._TestSession):
            for p in paths:
                resp = await self.client.get('/bili/seasons', params={'user': p})
                self.assertEqual(resp.status, 422, f'expected 422 for {p}')
                body = await resp.json()
                self.assertEqual(body['status'], 422)
                self.assertEqual(body['code'], 'INVALID_COOKIE')

            resp_pre = await self.client.get('/bili/archive/pre')
            self.assertEqual(resp_pre.status, 422)
            body_pre = await resp_pre.json()
            self.assertEqual(body_pre['status'], 422)
            self.assertEqual(body_pre['code'], 'INVALID_COOKIE')

    async def test_uploads_runs_path_validation_in_worker_thread(self):
        loop_thread_id = threading.get_ident()
        observed_thread_ids = []
        orig_validate = web_mod._validate_upload_request_paths

        def _spy_validate(files, cover_path):
            observed_thread_ids.append(threading.get_ident())
            return orig_validate(files, cover_path)

        done = threading.Event()
        with (
            patch.object(web_mod, '_validate_upload_request_paths', side_effect=_spy_validate),
            patch('biliup.uploader.biliup_uploader', side_effect=lambda *a, **kw: done.set()) as mock_uploader,
        ):
            # 1) 合法请求 -> 200，且校验在工作线程中执行
            r_ok = await self.client.post(
                '/v1/uploads',
                json={'files': ['clip.mp4'], 'params': {'template_name': 'tpl', 'cover_path': 'cover.jpg'}},
            )
            self.assertEqual(r_ok.status, 200)
            self.assertTrue(await asyncio.to_thread(done.wait, 5.0))

            # 2) 非法格式 -> 400，且校验在工作线程中执行
            r_400 = await self.client.post(
                '/v1/uploads',
                json={'files': ['cookies.json'], 'params': {'template_name': 'tpl'}},
            )
            self.assertEqual(r_400.status, 400)

            # 3) 越界路径 -> 403，且校验在工作线程中执行
            r_403 = await self.client.post(
                '/v1/uploads',
                json={'files': ['../escape.mp4'], 'params': {'template_name': 'tpl'}},
            )
            self.assertEqual(r_403.status, 403)
            self.assertEqual(mock_uploader.call_count, 1)

        self.assertEqual(len(observed_thread_ids), 3)
        for tid in observed_thread_ids:
            self.assertNotEqual(tid, loop_thread_id)


if __name__ == '__main__':
    unittest.main()
