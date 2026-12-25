import asyncio
import base64
import copy
import json
import logging
import os
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import httpx
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from biliup.common import title_translate as tt
from biliup.config import config
from biliup.database.models import BaseModel, Configuration, LiveStreamers


def _bootstrap_biliup_web():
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
        import biliup.app  # noqa: F401
        import biliup.uploader as uploader_mod
        import biliup.web as web_mod
        return web_mod, uploader_mod
    finally:
        asyncio.get_running_loop = orig_get_running_loop
        temp_loop.close()


web_mod, uploader_mod = _bootstrap_biliup_web()


def _basic_auth(password: str, username: str = 'biliup') -> str:
    token = base64.b64encode(f"{username}:{password}".encode('utf-8')).decode('ascii')
    return f"Basic {token}"


def _mock_httpx_response(status_code=200, json_data=None, text=''):
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    if json_data is not None:
        resp.json.return_value = json_data
        resp.text = json.dumps(json_data)
    else:
        resp.json.side_effect = ValueError('not json')
        resp.text = text
    return resp


class TestTitleTranslateCore(unittest.TestCase):
    def setUp(self):
        self._config_snapshot = {
            k: (v if k == 'PluginInfo' else copy.deepcopy(v))
            for k, v in config.data.items()
        }
        tt.clear_translation_cache()

    def tearDown(self):
        tt.clear_translation_cache()
        config.data.clear()
        config.data.update(self._config_snapshot)

    def test_is_youtube_url(self):
        for ok_url in [
            'https://www.youtube.com/watch?v=dQw4w9WgXcQ',
            'https://youtube.com/@ChannelName/streams',
            'https://m.youtube.com/@ChannelName/live',
            'http://youtu.be/abc123XYZ',
            'https://music.youtube.com/watch?v=123',
            ['https://live.bilibili.com/1', 'https://www.youtube.com/@test/videos'],
        ]:
            self.assertTrue(tt.is_youtube_url(ok_url), f'Expected YouTube URL: {ok_url}')

        for bad_url in [
            '',
            None,
            'https://live.bilibili.com/12345',
            'https://www.twitch.tv/someone',
            'https://evil-youtube.com/watch?v=1',
            'ftp://youtube.com/watch?v=1',
            'not-a-url',
        ]:
            self.assertFalse(tt.is_youtube_url(bad_url), f'Expected non-YouTube URL: {bad_url}')

    def test_is_foreign_title_heuristic(self):
        self.assertTrue(tt.is_foreign_title('Building a Home Lab Server With Old Hardware'))
        self.assertTrue(tt.is_foreign_title('雑談配信！今日もよろしく'))
        self.assertTrue(tt.is_foreign_title('한국어 라이브 방송'))
        self.assertTrue(tt.is_foreign_title('中字 How I Built a Custom Mechanical Keyboard From Scratch'))
        self.assertFalse(tt.is_foreign_title('【录播】APEX 排位上分'))
        self.assertFalse(tt.is_foreign_title('Minecraft 生存实况第3期'))
        self.assertFalse(tt.is_foreign_title('2026-12-25 Valorant 新赛季上分'))
        self.assertFalse(tt.is_foreign_title('2026-12-25'))
        self.assertFalse(tt.is_foreign_title('纯中文标题测试'))

    def test_clean_translated_title(self):
        raw = '<think>内部推理过程\n多行内容</think>\n  "「终极指南」\t从零搭建家庭服务器\r\n"  '
        self.assertEqual(tt.clean_translated_title(raw, max_chars=80), '「终极指南」 从零搭建家庭服务器')
        self.assertEqual(tt.clean_translated_title('<think>未闭合的思考内容', max_chars=80), '')
        self.assertEqual(len(tt.clean_translated_title('啊' * 100, max_chars=40)), 40)

    def test_mask_redact_restore_and_scrub(self):
        key = 'sk-proj-secret-1234567890abcd'
        masked = tt.mask_api_key(key)
        self.assertEqual(masked, 'sk-****abcd')
        self.assertTrue(tt.is_masked_api_key(masked, key))
        self.assertFalse(tt.is_masked_api_key('sk-****zzzz', key))
        self.assertEqual(tt.mask_api_key('short'), '****')
        self.assertEqual(tt.mask_api_key(''), '')

        original = {'title_translate_api_key': key, 'title_translate_model': 'gpt-4o-mini'}
        redacted = tt.redact_title_translate_api_key(original)
        self.assertEqual(redacted['title_translate_api_key'], masked)
        self.assertEqual(original['title_translate_api_key'], key)  # 不修改原 dict

        incoming = {'title_translate_api_key': masked}
        tt.restore_masked_api_key(incoming, original)
        self.assertEqual(incoming['title_translate_api_key'], key)

        scrubbed = tt.scrub_secret(f'Auth failed for {key} on upstream', key)
        self.assertNotIn(key, scrubbed)
        self.assertIn(masked, scrubbed)

    def test_url_builders(self):
        self.assertEqual(
            tt.build_chat_completions_url('https://api.openai.com/v1/'),
            'https://api.openai.com/v1/chat/completions',
        )
        self.assertEqual(
            tt.build_chat_completions_url('http://127.0.0.1:11434/v1/chat/completions'),
            'http://127.0.0.1:11434/v1/chat/completions',
        )
        self.assertEqual(
            tt.build_models_url('https://api.openai.com/v1/chat/completions'),
            'https://api.openai.com/v1/models',
        )
        self.assertEqual(
            tt.build_models_url('http://localhost:11434/v1/'),
            'http://localhost:11434/v1/models',
        )

    def test_override_different_api_base_host_does_not_leak_global_api_key(self):
        global_cfg = {
            'title_translate_enabled': True,
            'title_translate_api_base': 'https://api.openai.com/v1',
            'title_translate_api_key': 'sk-global-openai-secret',
            'title_translate_model': 'gpt-4o-mini',
        }
        # 1. 覆写不同主机（如本地 Ollama）且未提供 override key -> 不继承全局 key
        resolved_diff = tt.resolve_translate_config(global_cfg, {
            'override': {
                'title_translate_api_base': 'http://127.0.0.1:11434/v1',
                'title_translate_model': 'qwen2.5:7b',
            }
        })
        self.assertEqual(resolved_diff['api_base'], 'http://127.0.0.1:11434/v1')
        self.assertEqual(resolved_diff['api_key'], '')

        # 2. 仅覆写模型（同主机）-> 正常继承全局 key
        resolved_same = tt.resolve_translate_config(global_cfg, {
            'override': {'title_translate_model': 'gpt-4o'}
        })
        self.assertEqual(resolved_same['api_key'], 'sk-global-openai-secret')

        # 3. 覆写不同主机但自带 override key -> 使用自己的 key
        resolved_own = tt.resolve_translate_config(global_cfg, {
            'override': {
                'title_translate_api_base': 'https://api.deepseek.com/v1',
                'title_translate_api_key': 'sk-deepseek-own-key',
            }
        })
        self.assertEqual(resolved_own['api_key'], 'sk-deepseek-own-key')

    def test_inject_description_preserves_existing_credits_and_single_flight_coalescing(self):
        # 1. 原简介接近 2000 字且末尾含 @credit 占位符时，缩短前置原标题、绝不截断原简介
        existing_desc = ('简介内容' * 490) + ' @credit'
        long_orig = 'Very Long Original English Video Title That Should Be Trimmed Not Existing Desc ' * 3
        result_desc = tt.inject_original_title_into_description(existing_desc, long_orig)
        self.assertLessEqual(len(result_desc), tt.MAX_BILI_DESC_LEN)
        self.assertTrue(result_desc.endswith(existing_desc))
        self.assertTrue(result_desc.startswith('原标题：'))

        # 2. 并发请求同一 cache key 仅发起 1 次上游 HTTP 请求
        import threading
        started = threading.Event()
        release = threading.Event()
        call_count = 0

        def _slow_post(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            started.set()
            release.wait(timeout=3)
            return _mock_httpx_response(200, {
                'choices': [{'message': {'content': '并发去重后的翻译标题'}}]
            })

        mock_client = MagicMock()
        mock_client.__enter__.return_value = mock_client
        mock_client.post.side_effect = _slow_post

        resolved_cfg = {
            'api_base': 'https://api.example.com/v1',
            'api_key': 'sk-test-concurrent',
            'model': 'gpt-4o-mini',
            'mode': 'always',
            'prompt': '',
            'timeout': 5.0,
        }
        results = []
        with patch('biliup.common.title_translate.httpx.Client', return_value=mock_client):
            t1 = threading.Thread(
                target=lambda: results.append(tt.translate_title_cached('Concurrent Title', resolved_cfg))
            )
            t2 = threading.Thread(
                target=lambda: results.append(tt.translate_title_cached('Concurrent Title', resolved_cfg))
            )
            t1.start()
            self.assertTrue(started.wait(timeout=2))
            t2.start()
            time.sleep(0.05)
            release.set()
            t1.join(timeout=3)
            t2.join(timeout=3)

        self.assertEqual(call_count, 1)
        self.assertEqual(results, ['并发去重后的翻译标题', '并发去重后的翻译标题'])

    def test_non_youtube_is_skipped_completely(self):
        config.data.update({
            'title_translate_enabled': True,
            'title_translate_api_base': 'https://api.example.com/v1',
            'title_translate_api_key': 'sk-test-secret-1234',
            'title_translate_model': 'gpt-4o-mini',
            'title_translate_mode': 'always',
            'streamers': {
                'B站主播': {
                    'url': 'https://live.bilibili.com/123456',
                    'title': '【{streamer}】{title}',
                    'description': '原简介',
                }
            },
        })
        with patch('biliup.common.title_translate.httpx.Client') as mock_client_cls:
            data, ctx = uploader_mod.fmt_title_and_desc({
                'name': 'B站主播',
                'url': 'https://live.bilibili.com/123456',
                'title': 'Super Long English Stream Title ' * 4,
                'date': time.struct_time((2026, 12, 25, 10, 0, 0, 4, 359, 0)),
            })
            mock_client_cls.assert_not_called()
            self.assertIn('Super Long English', data['format_title'])
            self.assertEqual(ctx.get('description'), '原简介')

    def test_youtube_overflow_translates_placeholder_preserves_prefix_and_injects_desc(self):
        long_en = (
            'Building a Complete Custom Kubernetes Home Lab Cluster From Old ThinkPad Laptops '
            'With Full 2026 Benchmarks and Networking Deep Dive'
        )
        config.data.update({
            'title_translate_enabled': True,
            'title_translate_api_base': 'https://api.example.com/v1',
            'title_translate_api_key': 'sk-real-secret-9999',
            'title_translate_model': 'gpt-4o-mini',
            'title_translate_mode': 'on_overflow',
            'streamers': {
                'YT频道': {
                    'url': 'https://www.youtube.com/@demo/videos',
                    'title': '【{streamer}】%Y-%m-%d {title}',
                    'description': '来源：{url}',
                }
            },
        })

        captured_requests = []

        def _fake_post(url, json=None, headers=None):
            captured_requests.append((url, json, headers))
            return _mock_httpx_response(200, {
                'choices': [{'message': {'content': '"用旧 ThinkPad 搭建家庭 K8s 集群完全指南"'}}]
            })

        mock_client = MagicMock()
        mock_client.__enter__.return_value = mock_client
        mock_client.post.side_effect = _fake_post

        date_val = time.struct_time((2026, 12, 25, 10, 0, 0, 4, 359, 0))
        with patch('biliup.common.title_translate.httpx.Client', return_value=mock_client):
            data1, ctx1 = uploader_mod.fmt_title_and_desc({
                'name': 'YT频道',
                'url': 'https://www.youtube.com/@demo/videos',
                'title': long_en,
                'date': date_val,
            })
            # 第二次相同标题上传重试/多P 应命中 LRU 缓存，不重复请求
            data2, ctx2 = uploader_mod.fmt_title_and_desc({
                'name': 'YT频道',
                'url': 'https://www.youtube.com/@demo/videos',
                'title': long_en,
                'date': date_val,
            })

        self.assertEqual(len(captured_requests), 1)
        req_url, req_body, req_headers = captured_requests[0]
        self.assertEqual(req_url, 'https://api.example.com/v1/chat/completions')
        self.assertEqual(req_headers['Authorization'], 'Bearer sk-real-secret-9999')
        # 预算应扣除前缀长度：【YT频道】2026-12-25 (17 chars) => 预算 63
        self.assertIn('63 个字符', req_body['messages'][1]['content'])
        self.assertEqual(data1['format_title'], '【YT频道】2026-12-25 用旧 ThinkPad 搭建家庭 K8s 集群完全指南')
        self.assertLessEqual(len(data1['format_title']), 80)
        self.assertEqual(data1['format_title'], data2['format_title'])
        self.assertEqual(
            ctx1['description'],
            f'原标题：{long_en}\n\n来源：https://www.youtube.com/@demo/videos',
        )
        self.assertEqual(ctx1['description'], ctx2['description'])

    def test_description_dedup_when_template_already_contains_original_title(self):
        long_en = 'Very Long English Title About Mechanical Keyboards And Custom Switches ' * 2
        config.data.update({
            'title_translate_enabled': True,
            'title_translate_api_base': 'http://127.0.0.1:11434/v1',
            'title_translate_api_key': '',  # 本地 Ollama 无 Key
            'title_translate_model': 'qwen2.5:7b',
            'title_translate_mode': 'on_overflow',
            'streamers': {
                'YT无Key': {
                    'url': 'https://youtu.be/abc123',
                    'title': '{title}',
                    'description': '原视频标题：{title}',
                }
            },
        })
        mock_client = MagicMock()
        mock_client.__enter__.return_value = mock_client
        mock_client.post.return_value = _mock_httpx_response(200, {
            'choices': [{'message': {'content': '客制化机械键盘与轴体深度评测'}}]
        })
        with patch('biliup.common.title_translate.httpx.Client', return_value=mock_client):
            data, ctx = uploader_mod.fmt_title_and_desc({
                'name': 'YT无Key',
                'url': 'https://youtu.be/abc123',
                'title': long_en,
                'date': time.struct_time((2026, 12, 25, 10, 0, 0, 4, 359, 0)),
            })
        # Ollama 无 key 不发送 Authorization 头
        _, call_kwargs = mock_client.post.call_args
        self.assertNotIn('Authorization', call_kwargs['headers'])
        self.assertEqual(data['format_title'], '客制化机械键盘与轴体深度评测')
        # 简介模板已含 {title}，不应重复写入「原标题：」
        self.assertEqual(ctx['description'], f'原视频标题：{long_en}')
        self.assertFalse(ctx['description'].startswith('原标题：'))

    def test_api_failure_silently_falls_back_scrubs_secret_and_injects_desc_on_overflow(self):
        secret_key = 'sk-super-secret-value-8888'
        long_en = 'A' * 95
        config.data.update({
            'title_translate_enabled': True,
            'title_translate_api_base': 'https://api.example.com/v1',
            'title_translate_api_key': secret_key,
            'title_translate_model': 'gpt-4o-mini',
            'title_translate_mode': 'on_overflow',
            'streamers': {
                'YT故障': {
                    'url': 'https://www.youtube.com/watch?v=failtest',
                    'title': '{title}',
                }
            },
        })

        mock_client = MagicMock()
        mock_client.__enter__.return_value = mock_client
        mock_client.post.side_effect = httpx.ReadTimeout(f'timeout with {secret_key}')

        with self.assertLogs('biliup', level=logging.WARNING) as cm:
            with patch('biliup.common.title_translate.httpx.Client', return_value=mock_client):
                data, ctx = uploader_mod.fmt_title_and_desc({
                    'name': 'YT故障',
                    'url': 'https://www.youtube.com/watch?v=failtest',
                    'title': long_en,
                    'date': time.struct_time((2026, 12, 25, 10, 0, 0, 4, 359, 0)),
                })

        self.assertEqual(data['format_title'], long_en[:80])
        self.assertEqual(ctx['description'], f'原标题：{long_en}')
        joined_logs = '\n'.join(cm.output)
        self.assertNotIn(secret_key, joined_logs)

        # 失败结果不应被缓存：恢复后重试可以成功
        mock_client.post.side_effect = None
        mock_client.post.return_value = _mock_httpx_response(200, {
            'choices': [{'message': {'content': '重试成功后的中文标题'}}]
        })
        with patch('biliup.common.title_translate.httpx.Client', return_value=mock_client):
            data_retry, _ = uploader_mod.fmt_title_and_desc({
                'name': 'YT故障',
                'url': 'https://www.youtube.com/watch?v=failtest',
                'title': long_en,
                'date': time.struct_time((2026, 12, 25, 10, 0, 0, 4, 359, 0)),
            })
        self.assertEqual(data_retry['format_title'], '重试成功后的中文标题')

    def test_streamer_override_and_apply_translate_false_and_manual_upload(self):
        config.data.update({
            'title_translate_enabled': True,
            'title_translate_api_base': 'https://api.example.com/v1',
            'title_translate_api_key': 'sk-global-key-1234',
            'title_translate_model': 'gpt-4o-mini',
            'title_translate_mode': 'always',
            'streamers': {
                'YT关闭覆写': {
                    'url': 'https://www.youtube.com/@disabled/videos',
                    'title': '{title}',
                    'override': {'title_translate_enabled': False},
                },
                'YT改模型': {
                    'url': 'https://www.youtube.com/@custom/videos',
                    'title': '{title}',
                    'override': {'title_translate_model': 'deepseek-chat'},
                },
            },
        })
        mock_client = MagicMock()
        mock_client.__enter__.return_value = mock_client
        mock_client.post.return_value = _mock_httpx_response(200, {
            'choices': [{'message': {'content': '自定义模型翻译结果'}}]
        })
        date_val = time.struct_time((2026, 12, 25, 10, 0, 0, 4, 359, 0))
        with patch('biliup.common.title_translate.httpx.Client', return_value=mock_client):
            # 1. override 关闭翻译 -> 不调用 API
            d_off, _ = uploader_mod.fmt_title_and_desc({
                'name': 'YT关闭覆写',
                'url': 'https://www.youtube.com/@disabled/videos',
                'title': 'Short English Title',
                'date': date_val,
            })
            self.assertEqual(d_off['format_title'], 'Short English Title')
            self.assertEqual(mock_client.post.call_count, 0)

            # 2. apply_translate=False（handler 补全元数据阶段）-> 不调用 API
            d_skip, _ = uploader_mod.fmt_title_and_desc({
                'name': 'YT改模型',
                'url': 'https://www.youtube.com/@custom/videos',
                'title': 'Short English Title',
                'date': date_val,
            }, apply_translate=False)
            self.assertEqual(d_skip['format_title'], 'Short English Title')
            self.assertEqual(mock_client.post.call_count, 0)

            # 3. override 自定义模型生效
            d_custom, ctx_custom = uploader_mod.fmt_title_and_desc({
                'name': 'YT改模型',
                'url': 'https://www.youtube.com/@custom/videos',
                'title': 'Short English Title',
                'date': date_val,
            })
            self.assertEqual(d_custom['format_title'], '自定义模型翻译结果')
            self.assertEqual(ctx_custom['description'], '原标题：Short English Title')
            self.assertEqual(mock_client.post.call_args.kwargs['json']['model'], 'deepseek-chat')

            # 4. 手动上传 fmt_title_and_desc_m 带 YouTube URL 时生效，不带 URL 不触发
            d_manual, ctx_manual = uploader_mod.fmt_title_and_desc_m({
                'name': 'manual',
                'url': 'https://www.youtube.com/watch?v=manual1',
                'title': '{title}',
                'room_title': 'Manual Upload English Video Title',
                'date': date_val,
            })
            self.assertEqual(d_manual['format_title'], '自定义模型翻译结果')
            self.assertEqual(ctx_manual['description'], '原标题：Manual Upload English Video Title')

            before_calls = mock_client.post.call_count
            d_manual_no_url, _ = uploader_mod.fmt_title_and_desc_m({
                'name': 'manual',
                'title': '{title}',
                'room_title': 'No URL English Title',
                'date': date_val,
            })
            self.assertEqual(d_manual_no_url['format_title'], 'No URL English Title')
            self.assertEqual(mock_client.post.call_count, before_calls)


class TestTitleTranslateWebAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._orig_password = web_mod.GLOBAL_PASSWORD
        self._orig_cwd = os.getcwd()
        self._config_snapshot = {
            k: (v if k == 'PluginInfo' else copy.deepcopy(v))
            for k, v in config.data.items()
        }
        self._tmpdir = tempfile.TemporaryDirectory()
        os.chdir(self._tmpdir.name)
        db_path = os.path.join(self._tmpdir.name, 'test.sqlite3')
        self._test_engine = create_engine(f'sqlite:///{db_path}', connect_args={'check_same_thread': False})
        BaseModel.metadata.create_all(self._test_engine)
        self._TestSession = sessionmaker(bind=self._test_engine)
        self._orig_session_local = web_mod.SessionLocal
        web_mod.SessionLocal = self._TestSession
        import biliup.app as app_mod
        self._orig_plugin_info = app_mod.context.get('PluginInfo')
        app_mod.context['PluginInfo'] = MagicMock()
        app_mod.context['PluginInfo'].url_status = {}
        tt.clear_translation_cache()

    async def asyncTearDown(self):
        web_mod._shutdown_qr_pool()
        import biliup.app as app_mod
        if self._orig_plugin_info is not None:
            app_mod.context['PluginInfo'] = self._orig_plugin_info
        web_mod.SessionLocal = self._orig_session_local
        self._test_engine.dispose()
        os.chdir(self._orig_cwd)
        self._tmpdir.cleanup()
        web_mod.set_global_password(self._orig_password)
        config.data.clear()
        config.data.update(self._config_snapshot)
        tt.clear_translation_cache()

    async def _make_client(self, password=None) -> TestClient:
        app = web_mod.create_app(password=password, static_dir=self._tmpdir.name)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def test_configuration_validation_redaction_and_masked_key_preservation(self):
        client = await self._make_client(password=None)

        # 1. 开启翻译但缺少 api_base / model -> 400
        r_bad = await client.put('/v1/configuration', json={
            'title_translate_enabled': True,
            'title_translate_api_base': '',
            'title_translate_model': '',
        })
        self.assertEqual(r_bad.status, 400)

        # 2. 非法 mode / timeout -> 400
        r_bad_mode = await client.put('/v1/configuration', json={
            'title_translate_mode': 'invalid_mode',
        })
        self.assertEqual(r_bad_mode.status, 400)
        r_bad_timeout = await client.put('/v1/configuration', json={
            'title_translate_timeout': 999,
        })
        self.assertEqual(r_bad_timeout.status, 400)

        # 3. 保存真实 api_key -> PUT 与 GET 返回脱敏掩码，DB 中保留明文
        real_key = 'sk-real-openai-key-9876'
        r_save = await client.put('/v1/configuration', json={
            'title_translate_enabled': True,
            'title_translate_api_base': 'https://api.openai.com/v1/',
            'title_translate_api_key': real_key,
            'title_translate_model': 'gpt-4o-mini',
            'title_translate_mode': 'always',
            'title_translate_timeout': 15,
        })
        self.assertEqual(r_save.status, 200)
        save_text = await r_save.text()
        self.assertNotIn(real_key, save_text)
        self.assertIn('sk-****9876', save_text)

        r_get = await client.get('/v1/configuration')
        self.assertEqual(r_get.status, 200)
        got = await r_get.json()
        self.assertEqual(got['title_translate_api_key'], 'sk-****9876')
        self.assertEqual(got['title_translate_api_base'], 'https://api.openai.com/v1')
        self.assertEqual(config.data['title_translate_api_key'], real_key)

        # 4. 原样带脱敏占位符再次 PUT -> 后端自动还原并保留 DB 中的原明文 Key
        got['title_translate_timeout'] = 20
        r_resave = await client.put('/v1/configuration', json=got)
        self.assertEqual(r_resave.status, 200)
        self.assertEqual(config.data['title_translate_api_key'], real_key)
        self.assertEqual(config.data['title_translate_timeout'], 20)

        # 5. 显式提交空串 -> 允许清空（兼容 Ollama 无 Key）
        got['title_translate_api_key'] = ''
        r_clear = await client.put('/v1/configuration', json=got)
        self.assertEqual(r_clear.status, 200)
        self.assertEqual(config.data['title_translate_api_key'], '')

    async def test_streamer_override_api_key_redaction_and_restore(self):
        client = await self._make_client(password=None)
        ov_key = 'sk-streamer-only-secret-4321'

        r_post = await client.post('/v1/streamers', json={
            'remark': 'yt_demo',
            'url': 'https://www.youtube.com/@demo/videos',
            'override': {
                'title_translate_enabled': True,
                'title_translate_api_key': ov_key,
                'title_translate_model': 'deepseek-chat',
            },
        })
        self.assertEqual(r_post.status, 200)
        post_body = await r_post.json()
        self.assertEqual(post_body['override']['title_translate_api_key'], 'sk-****4321')
        self.assertNotIn(ov_key, json.dumps(post_body))

        r_list = await client.get('/v1/streamers')
        self.assertEqual(r_list.status, 200)
        items = await r_list.json()
        self.assertEqual(items[0]['override']['title_translate_api_key'], 'sk-****4321')

        # 原样带掩码修改其他字段 PUT -> DB 仍保留原明文 override key
        put_payload = {
            'id': post_body['id'],
            'remark': 'yt_demo',
            'url': 'https://www.youtube.com/@demo/videos',
            'override': {
                'title_translate_enabled': True,
                'title_translate_api_key': 'sk-****4321',
                'title_translate_model': 'gpt-4o-mini',
            },
        }
        r_put = await client.put('/v1/streamers', json=put_payload)
        self.assertEqual(r_put.status, 200)
        put_resp = await r_put.json()
        self.assertEqual(put_resp['override']['title_translate_api_key'], 'sk-****4321')
        with self._TestSession() as db:
            row = db.get(LiveStreamers, post_body['id'])
            self.assertEqual(row.override['title_translate_api_key'], ov_key)

    async def test_models_and_test_endpoints_auth_masked_key_and_override_isolation(self):
        auth_client = await self._make_client(password='pass123')
        headers = {'Authorization': _basic_auth('pass123')}

        # 未鉴权 -> 401
        self.assertEqual((await auth_client.post('/v1/title-translate/models', json={})).status, 401)
        self.assertEqual((await auth_client.post('/v1/title-translate/test', json={})).status, 401)

        # 先保存全局配置（含真实 Key）
        global_key = 'sk-global-live-key-7777'
        r_cfg = await auth_client.put('/v1/configuration', headers=headers, json={
            'title_translate_enabled': True,
            'title_translate_api_base': 'https://api.example.com/v1',
            'title_translate_api_key': global_key,
            'title_translate_model': 'gpt-4o-mini',
        })
        self.assertEqual(r_cfg.status, 200)

        # 创建主播用于测试 override 拉取模型
        r_streamer = await auth_client.post('/v1/streamers', headers=headers, json={
            'remark': 'yt_models',
            'url': 'https://www.youtube.com/@models/videos',
            'override': {},
        })
        streamer_id = (await r_streamer.json())['id']

        mock_client = MagicMock()
        mock_client.__enter__.return_value = mock_client
        mock_client.get.return_value = _mock_httpx_response(200, {
            'data': [{'id': 'gpt-4o-mini'}, {'id': 'deepseek-chat'}, {'id': 'gpt-4o-mini'}]
        })
        mock_client.post.return_value = _mock_httpx_response(200, {
            'choices': [{'message': {'content': '用旧笔记本从零搭建家庭服务器指南'}}]
        })

        with patch('biliup.common.title_translate.httpx.Client', return_value=mock_client):
            # 1. 全局表单携带脱敏占位符拉取上游模型 -> 自动还原真实 Key
            r_models = await auth_client.post('/v1/title-translate/models', headers=headers, json={
                'title_translate_api_base': 'https://api.example.com/v1/chat/completions',
                'title_translate_api_key': 'sk-****7777',
            })
            self.assertEqual(r_models.status, 200)
            m_body = await r_models.json()
            self.assertEqual(m_body['models'], ['deepseek-chat', 'gpt-4o-mini'])
            self.assertEqual(mock_client.get.call_args.args[0], 'https://api.example.com/v1/models')
            self.assertEqual(mock_client.get.call_args.kwargs['headers']['Authorization'], f'Bearer {global_key}')

            # 2. 单主播覆写留空 api_base/key -> 继承全局获取模型
            r_ov_models = await auth_client.post('/v1/title-translate/models', headers=headers, json={
                'streamer_id': streamer_id,
            })
            self.assertEqual(r_ov_models.status, 200)
            self.assertEqual(mock_client.get.call_args.kwargs['headers']['Authorization'], f'Bearer {global_key}')

            # 3. 单主播覆写填写了不同的 api_base（无论是否带空 key）-> 不把全局 Key 发给新地址
            r_ov_diff = await auth_client.post('/v1/title-translate/models', headers=headers, json={
                'streamer_id': streamer_id,
                'title_translate_api_base': 'http://127.0.0.1:11434/v1',
            })
            self.assertEqual(r_ov_diff.status, 200)
            self.assertEqual(mock_client.get.call_args.args[0], 'http://127.0.0.1:11434/v1/models')
            self.assertNotIn('Authorization', mock_client.get.call_args.kwargs['headers'])

            # 3b. 单主播已保存自定义 override api_base，前端显式清空 api_base 预览 -> 回退全局配置而非沿用旧 override
            r_ov_custom = await auth_client.post('/v1/streamers', headers=headers, json={
                'remark': 'yt_cleared',
                'url': 'https://www.youtube.com/@cleared/videos',
                'override': {
                    'title_translate_api_base': 'https://override-only.example.com/v1',
                    'title_translate_api_key': 'sk-override-key-9999',
                },
            })
            cleared_id = (await r_ov_custom.json())['id']
            r_ov_clear_preview = await auth_client.post('/v1/title-translate/models', headers=headers, json={
                'streamer_id': cleared_id,
                'title_translate_api_base': '',
                'title_translate_api_key': '',
            })
            self.assertEqual(r_ov_clear_preview.status, 200)
            self.assertEqual(mock_client.get.call_args.args[0], 'https://api.example.com/v1/models')
            self.assertEqual(mock_client.get.call_args.kwargs['headers']['Authorization'], f'Bearer {global_key}')

            # 3c. 全局请求修改了不同 api_base 但携带原脱敏占位符 -> 不向新主机恢复旧全局 Key
            r_global_diff_host = await auth_client.post('/v1/title-translate/models', headers=headers, json={
                'title_translate_api_base': 'https://other-provider.example.com/v1',
                'title_translate_api_key': 'sk-****7777',
            })
            self.assertEqual(r_global_diff_host.status, 200)
            self.assertEqual(mock_client.get.call_args.args[0], 'https://other-provider.example.com/v1/models')
            self.assertNotIn('Authorization', mock_client.get.call_args.kwargs['headers'])

            # 4. 测试连通性端点携带脱敏占位符 -> 自动还原真实 Key 并返回翻译预览
            r_test = await auth_client.post('/v1/title-translate/test', headers=headers, json={
                'title_translate_api_base': 'https://api.example.com/v1',
                'title_translate_api_key': 'sk-****7777',
                'title_translate_model': 'gpt-4o-mini',
            })
            self.assertEqual(r_test.status, 200)
            t_body = await r_test.json()
            self.assertTrue(t_body['ok'])
            self.assertEqual(t_body['translated_title'], '用旧笔记本从零搭建家庭服务器指南')
            self.assertEqual(mock_client.post.call_args.kwargs['headers']['Authorization'], f'Bearer {global_key}')

        # 5. 上游 401 错误返回 502 且不泄露 api_key
        mock_client.post.return_value = _mock_httpx_response(401, {
            'error': {'message': f'Incorrect API key provided: {global_key}'}
        })
        with patch('biliup.common.title_translate.httpx.Client', return_value=mock_client):
            r_err = await auth_client.post('/v1/title-translate/test', headers=headers, json={
                'title_translate_api_base': 'https://api.example.com/v1',
                'title_translate_api_key': 'sk-****7777',
                'title_translate_model': 'gpt-4o-mini',
            })
            self.assertEqual(r_err.status, 502)
            err_text = await r_err.text()
            self.assertNotIn(global_key, err_text)
            self.assertIn('401', err_text)


if __name__ == '__main__':
    unittest.main()
