import asyncio
import types
from unittest.mock import MagicMock

import pytest

import tests  # noqa: F401
import biliup.plugins.twitch as twitch_mod
from biliup.config import config


@pytest.fixture(autouse=True)
def _reset_twitch_cookie_state(monkeypatch):
    monkeypatch.setattr(twitch_mod.TwitchUtils, '_invalid_auth_token', None)
    orig_user = config.data.get('user')
    monkeypatch.setitem(config.data, 'user', dict(orig_user) if isinstance(orig_user, dict) else {})
    yield
    twitch_mod.TwitchUtils._invalid_auth_token = None


def _extract_auth_token_from_cookiefile(cookiefile):
    if cookiefile is None:
        return None
    content = cookiefile.getvalue()
    for line in content.splitlines():
        parts = line.split('\t')
        if len(parts) >= 7 and parts[5] == 'auth-token':
            return parts[6]
    return None


def test_twitch_videos_concurrent_cookie_swap_preserves_new_token(monkeypatch):
    config.data['user'] = {'twitch_cookie': 'old_tok'}
    seen_tokens = []

    class FakeYdl:
        def __init__(self, opts=None):
            self.opts = opts or {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False, process=True):
            tok = _extract_auth_token_from_cookiefile(self.opts.get('cookiefile'))
            seen_tokens.append(tok)
            if len(seen_tokens) == 1:
                assert tok == 'old_tok'
                # Simulate user saving new twitch_cookie via WebUI while sync extract_info is in flight
                config.data['user']['twitch_cookie'] = 'new_tok'
                raise RuntimeError('HTTP Error 401: Unauthorized')
            assert tok == 'new_tok'
            if not process:
                return {'entries': [{'url': 'https://www.twitch.tv/videos/1001'}]}
            return {
                'title': 'Swapped VOD',
                'url': 'https://cdn.example/vod.m3u8',
                'thumbnails': [{'url': 'https://cdn.example/thumb.jpg'}],
            }

        def in_download_archive(self, entry):
            return False

    fake_ydl_mod = types.SimpleNamespace(__name__='yt_dlp', YoutubeDL=FakeYdl)
    monkeypatch.setattr(twitch_mod, '_resolve_yt_dlp', lambda: fake_ydl_mod)

    tv = twitch_mod.TwitchVideos('t', 'https://www.twitch.tv/streamer/videos')
    assert asyncio.run(tv.acheck_stream(False)) is True
    assert tv.room_title == 'Swapped VOD'
    assert seen_tokens == ['old_tok', 'new_tok', 'new_tok']
    assert twitch_mod.TwitchUtils._invalid_auth_token is None
    assert twitch_mod.TwitchUtils.get_auth_token() == 'new_tok'


@pytest.mark.parametrize('user_cfg', [{'twitch_cookie': ''}, {'twitch_cookie': None}, None], ids=['empty', 'none', 'no-user'])
def test_twitch_videos_empty_token_unauthorized_no_infinite_loop(monkeypatch, user_cfg):
    config.data['user'] = user_cfg
    extract_calls = []

    class AlwaysUnauthorizedYdl:
        def __init__(self, opts=None):
            self.opts = opts or {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False, process=True):
            extract_calls.append(_extract_auth_token_from_cookiefile(self.opts.get('cookiefile')))
            raise RuntimeError('401 Unauthorized')

    fake_ydl_mod = types.SimpleNamespace(__name__='yt_dlp', YoutubeDL=AlwaysUnauthorizedYdl)
    monkeypatch.setattr(twitch_mod, '_resolve_yt_dlp', lambda: fake_ydl_mod)

    tv = twitch_mod.TwitchVideos('t', 'https://www.twitch.tv/streamer/videos')
    assert asyncio.run(tv.acheck_stream(False)) is False
    assert extract_calls == [None]
    assert twitch_mod.TwitchUtils._invalid_auth_token is None


def test_twitch_videos_bad_token_invalidated_then_stops_without_looping(monkeypatch):
    config.data['user'] = {'twitch_cookie': 'bad_tok'}
    seen_tokens = []

    class AlwaysUnauthorizedYdl:
        def __init__(self, opts=None):
            self.opts = opts or {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False, process=True):
            seen_tokens.append(_extract_auth_token_from_cookiefile(self.opts.get('cookiefile')))
            raise RuntimeError('401 Unauthorized')

    fake_ydl_mod = types.SimpleNamespace(__name__='yt_dlp', YoutubeDL=AlwaysUnauthorizedYdl)
    monkeypatch.setattr(twitch_mod, '_resolve_yt_dlp', lambda: fake_ydl_mod)

    tv = twitch_mod.TwitchVideos('t', 'https://www.twitch.tv/streamer/videos')
    assert asyncio.run(tv.acheck_stream(False)) is False
    assert seen_tokens == ['bad_tok', None]
    assert twitch_mod.TwitchUtils._invalid_auth_token == 'bad_tok'


def test_twitch_post_gql_concurrent_cookie_swap_preserves_new_token(monkeypatch):
    config.data['user'] = {'twitch_cookie': 'old_tok'}
    sent_auth = []

    async def _fake_post(url, json=None, headers=None, timeout=None):
        sent_auth.append((headers or {}).get('Authorization'))
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        if len(sent_auth) == 1:
            assert sent_auth[-1] == 'OAuth old_tok'
            # User updates cookie concurrently before this coroutine processes the response
            config.data['user']['twitch_cookie'] = 'new_tok'
            resp.json.return_value = {'error': 'Unauthorized', 'status': 401, 'message': 'invalid oauth token'}
        else:
            assert sent_auth[-1] == 'OAuth new_tok'
            resp.json.return_value = {'data': {'user': {'stream': {'type': 'live'}}}}
        return resp

    monkeypatch.setattr(twitch_mod.client, 'post', _fake_post)

    result = asyncio.run(twitch_mod.TwitchUtils.post_gql({'query': 'query { user { id } }'}))
    assert result == {'data': {'user': {'stream': {'type': 'live'}}}}
    assert sent_auth == ['OAuth old_tok', 'OAuth new_tok']
    assert twitch_mod.TwitchUtils._invalid_auth_token is None
    assert twitch_mod.TwitchUtils.get_auth_token() == 'new_tok'


def test_twitch_post_gql_empty_token_unauthorized_no_recursion_error(monkeypatch):
    config.data['user'] = {}
    sent_auth = []

    async def _fake_post(url, json=None, headers=None, timeout=None):
        sent_auth.append((headers or {}).get('Authorization'))
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {'error': 'Unauthorized', 'status': 401}
        return resp

    monkeypatch.setattr(twitch_mod.client, 'post', _fake_post)

    single_res = asyncio.run(twitch_mod.TwitchUtils.post_gql({'query': 'q'}))
    assert single_res == {}
    assert sent_auth == [None]

    list_res = asyncio.run(twitch_mod.TwitchUtils.post_gql([{'query': 'q1'}]))
    assert list_res == []
    assert sent_auth == [None, None]
    assert twitch_mod.TwitchUtils._invalid_auth_token is None


def test_twitch_invalid_auth_token_backwards_compat_direct_call():
    config.data['user'] = {}
    twitch_mod.TwitchUtils.invalid_auth_token()
    assert twitch_mod.TwitchUtils._invalid_auth_token is None

    config.data['user'] = {'twitch_cookie': 'cur_tok'}
    twitch_mod.TwitchUtils.invalid_auth_token()
    assert twitch_mod.TwitchUtils._invalid_auth_token == 'cur_tok'


def test_twitch_post_gql_chunked_invalid_token_stops_sending_stale_auth(monkeypatch):
    config.data['user'] = {'twitch_cookie': 'bad_tok'}
    sent_auth = []

    async def _fake_post(url, json=None, headers=None, timeout=None):
        auth = (headers or {}).get('Authorization')
        sent_auth.append(auth)
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        if auth == 'OAuth bad_tok':
            resp.json.return_value = {'error': 'Unauthorized', 'status': 401}
        else:
            assert auth is None
            resp.json.return_value = [{'data': {'id': item['id']}} for item in json]
        return resp

    monkeypatch.setattr(twitch_mod.client, 'post', _fake_post)

    ops = [{'id': i} for i in range(35)]
    result = asyncio.run(twitch_mod.TwitchUtils.post_gql(ops))
    assert len(result) == 35
    assert [r['data']['id'] for r in result] == list(range(35))
    assert sent_auth == ['OAuth bad_tok', None, None]
    assert twitch_mod.TwitchUtils._invalid_auth_token == 'bad_tok'


def test_twitch_post_gql_chunked_concurrent_cookie_swap_uses_new_token_across_chunks(monkeypatch):
    config.data['user'] = {'twitch_cookie': 'old_tok'}
    sent_auth = []

    async def _fake_post(url, json=None, headers=None, timeout=None):
        auth = (headers or {}).get('Authorization')
        sent_auth.append(auth)
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        if len(sent_auth) == 1:
            assert auth == 'OAuth old_tok'
            config.data['user']['twitch_cookie'] = 'new_tok'
            resp.json.return_value = {'error': 'Unauthorized', 'status': 401}
        else:
            assert auth == 'OAuth new_tok'
            resp.json.return_value = [{'data': {'id': item['id']}} for item in json]
        return resp

    monkeypatch.setattr(twitch_mod.client, 'post', _fake_post)

    ops = [{'id': i} for i in range(35)]
    result = asyncio.run(twitch_mod.TwitchUtils.post_gql(ops))
    assert len(result) == 35
    assert [r['data']['id'] for r in result] == list(range(35))
    assert sent_auth == ['OAuth old_tok', 'OAuth new_tok', 'OAuth new_tok']
    assert twitch_mod.TwitchUtils._invalid_auth_token is None

