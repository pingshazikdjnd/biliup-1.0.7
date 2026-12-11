import asyncio
import copy
import importlib
import json
import os
import queue
import signal
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import tests  # noqa: F401
import biliup
import biliup.__main__ as main_mod
import biliup.app as app_mod
import biliup.common.tools as tools_mod
import biliup.downloader as downloader_mod
import biliup.engine.download as download_mod
import biliup.plugins.youtube as youtube_mod
import biliup.web as web_mod
from biliup.config import config
from biliup.database.models import BaseModel, Configuration, LiveStreamers, UploadStreamers


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config_snapshot = {
        k: (v if k == 'PluginInfo' else copy.deepcopy(v))
        for k, v in config.data.items()
    }
    has_pi = 'PluginInfo' in app_mod.context
    pi_snapshot = app_mod.context.get('PluginInfo')
    pending_snapshot = set(app_mod.pending_download_urls)
    with download_mod._active_downloads_lock:
        active_snapshot = dict(download_mod._active_downloads)
        shutting_down_snapshot = download_mod._downloads_shutting_down
        gen_snapshot = dict(download_mod._url_invalidation_gen)
        download_mod._active_downloads.clear()
        download_mod._downloads_shutting_down = False
        download_mod._url_invalidation_gen.clear()
    download_mod.clear_disk_full_cooldown()

    config.data.clear()
    config.data.update({
        'streamers': {},
        'url_upload_count': {},
        'upload_filename': [],
        'file_upload_count': {},
        'sync_downloader_map': {},
    })
    app_mod.pending_download_urls.clear()

    engine = create_engine(
        f'sqlite:///{tmp_path / "test_fixes.sqlite3"}',
        connect_args={'check_same_thread': False},
    )
    BaseModel.metadata.create_all(engine)
    TestSession = sessionmaker(bind=engine, autocommit=False)

    try:
        yield tmp_path, TestSession
    finally:
        download_mod.clear_disk_full_cooldown()
        engine.dispose()
        with download_mod._active_downloads_lock:
            download_mod._active_downloads.clear()
            download_mod._active_downloads.update(active_snapshot)
            download_mod._downloads_shutting_down = shutting_down_snapshot
            download_mod._url_invalidation_gen.clear()
            download_mod._url_invalidation_gen.update(gen_snapshot)
        app_mod.pending_download_urls.clear()
        app_mod.pending_download_urls.update(pending_snapshot)
        if has_pi:
            app_mod.context['PluginInfo'] = pi_snapshot
        else:
            app_mod.context.pop('PluginInfo', None)
        config.data.clear()
        config.data.update(config_snapshot)


def _run_with_bg_loop(fn):
    bg_loop = asyncio.new_event_loop()
    bg_thread = threading.Thread(target=bg_loop.run_forever, daemon=True)
    bg_thread.start()
    try:
        with patch.object(download_mod, 'loop', bg_loop):
            return fn()
    finally:
        bg_loop.call_soon_threadsafe(bg_loop.stop)
        bg_thread.join(timeout=2)
        bg_loop.close()


# ---------------------------------------------------------------------------
# Issue #1: YoutubeLive yt-dlp 2026.12.6 metadata & manifest_url extraction
# ---------------------------------------------------------------------------

def _make_fake_ydl_cls(info_payload):
    class _FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False, process=True):
            return info_payload

        def download(self, urls):
            self.downloaded_urls = list(urls)

    return _FakeYDL


def test_youtube_live_extracts_formats_manifest_url_and_metadata_defensively(monkeypatch):
    info = {
        'live_status': 'is_live',
        'title': 'Fallback Title Only',
        # fulltitle, thumbnail, webpage_url, top-level manifest_url intentionally omitted
        'formats': [
            {'protocol': 'mhtml', 'url': 'https://storyboard.example/sb.mhtml'},
            {'protocol': 'http_dash_segments', 'manifest_url': 'https://dash.example/live.mpd'},
            {'protocol': 'm3u8_native', 'manifest_url': 'https://hls.example/master.m3u8'},
        ],
    }
    fake_ydl_mod = SimpleNamespace(
        YoutubeDL=_make_fake_ydl_cls(info),
        DownloadError=type('DownloadError', (Exception,), {}),
    )
    monkeypatch.setattr(youtube_mod, 'yt_dlp', fake_ydl_mod)
    monkeypatch.setattr(youtube_mod, 'get_yt_dlp', lambda: fake_ydl_mod)
    monkeypatch.setattr(youtube_mod, 'build_youtube_ydl_opts', lambda opts, *, cfg, for_download: opts)

    yt_live = youtube_mod.YoutubeLive('主播YT', 'https://www.youtube.com/@chan/live')
    yt_live.downloader = 'stream-gears'

    assert asyncio.run(yt_live.acheck_stream(is_check=True)) is True
    assert asyncio.run(yt_live.acheck_stream(is_check=False)) is True
    assert yt_live.room_title == 'Fallback Title Only'
    assert yt_live.live_cover_url is None
    assert yt_live.raw_stream_url == 'https://hls.example/master.m3u8'
    assert yt_live._YoutubeLive__webpage_url == 'https://www.youtube.com/@chan/live'


def test_youtube_live_requested_formats_and_url_fallback_priority():
    assert youtube_mod._extract_live_stream_url({
        'manifest_url': 'https://top.example/live.m3u8',
        'requested_formats': [{'protocol': 'm3u8_native', 'manifest_url': 'https://req.example/live.m3u8'}],
    }) == 'https://top.example/live.m3u8'

    assert youtube_mod._extract_live_stream_url({
        'requested_formats': [
            {'protocol': 'https', 'url': 'https://video.example/v', 'vcodec': 'avc1'},
            {'protocol': 'https', 'url': 'https://audio.example/a', 'vcodec': 'none', 'acodec': 'mp4a'},
        ],
        'formats': [
            {'protocol': 'http_dash_segments', 'manifest_url': 'https://dash.example/live.mpd'},
        ],
    }) == 'https://dash.example/live.mpd'

    assert youtube_mod._extract_live_stream_url({
        'formats': [
            {'protocol': 'mhtml', 'url': 'https://sb.example/sb.mhtml'},
            {'protocol': 'https', 'vcodec': 'none', 'acodec': 'mp4a', 'url': 'https://audio.example/a'},
            {'protocol': 'https', 'vcodec': 'vp9', 'url': 'https://video.example/v'},
        ],
    }) == 'https://video.example/v'

    assert youtube_mod._extract_live_stream_url({
        'formats': [{'protocol': 'mhtml', 'url': 'https://sb.example/sb.mhtml'}],
    }) is None

    # HLS url must outrank DASH .mpd even when DASH appears first in formats
    assert youtube_mod._extract_live_stream_url({
        'formats': [
            {'protocol': 'http_dash_segments', 'manifest_url': 'https://dash.example/live.mpd'},
            {'protocol': 'm3u8_native', 'url': 'https://hls.example/stream.m3u8', 'vcodec': 'avc1'},
        ],
    }) == 'https://hls.example/stream.m3u8'

    # hls_only=True (used by stream-gears) must never return a DASH .mpd manifest
    assert youtube_mod._extract_live_stream_url({
        'manifest_url': 'https://dash.example/top.mpd',
        'formats': [
            {'protocol': 'http_dash_segments', 'manifest_url': 'https://dash.example/live.mpd'},
        ],
    }, hls_only=True) is None

    assert youtube_mod._extract_live_stream_url({
        'manifest_url': 'https://dash.example/top.mpd',
        'formats': [
            {'protocol': 'm3u8_native', 'url': 'https://hls.example/live.m3u8', 'vcodec': 'avc1'},
        ],
    }, hls_only=True) == 'https://hls.example/live.m3u8'


def test_youtube_live_stream_gears_rejects_dash_only_formats(monkeypatch, isolated_env):
    info = {
        'live_status': 'is_live',
        'title': 'DASH Only Live',
        'webpage_url': 'https://www.youtube.com/watch?v=dash_only',
        'formats': [
            {'protocol': 'http_dash_segments', 'manifest_url': 'https://dash.example/live.mpd'},
        ],
    }

    class _FakeYDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def extract_info(self, url, download=False):
            return copy.deepcopy(info)

    monkeypatch.setattr(youtube_mod, 'get_yt_dlp', lambda: SimpleNamespace(YoutubeDL=_FakeYDL))
    monkeypatch.setattr(youtube_mod, 'yt_dlp', SimpleNamespace(YoutubeDL=_FakeYDL))
    monkeypatch.setattr(youtube_mod, 'build_youtube_ydl_opts', lambda opts, **kw: dict(opts))

    yt_sg = youtube_mod.YoutubeLive('yt_dash', 'https://www.youtube.com/@chan/live')
    yt_sg.downloader = 'stream-gears'
    assert asyncio.run(yt_sg.acheck_stream(is_check=True)) is True
    assert asyncio.run(yt_sg.acheck_stream(is_check=False)) is False
    assert yt_sg.raw_stream_url is None

    yt_sl = youtube_mod.YoutubeLive('yt_dash_sl', 'https://www.youtube.com/@chan/live')
    yt_sl.downloader = 'streamlink'
    assert asyncio.run(yt_sl.acheck_stream(is_check=False)) is True
    assert yt_sl.raw_stream_url == 'https://dash.example/live.mpd'


@pytest.mark.parametrize(
    'downloader_name,expected_is_false_check',
    [
        ('stream-gears', False),
        ('streamlink', True),
        ('sync-downloader', True),
        ('ytarchive', True),
        ('yt-dlp', True),
    ],
)
def test_youtube_live_is_check_vs_downloader_when_no_stream_url(
    monkeypatch, isolated_env, downloader_name, expected_is_false_check
):
    info = {
        'live_status': 'is_live',
        'webpage_url': 'https://www.youtube.com/watch?v=live_xyz',
        # No manifest_url and no formats
    }
    download_calls = []

    class _TrackingYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False, process=True):
            return info

        def download(self, urls):
            download_calls.append(list(urls))

    fake_ydl_mod = SimpleNamespace(
        YoutubeDL=_TrackingYDL,
        DownloadError=type('DownloadError', (Exception,), {}),
    )
    monkeypatch.setattr(youtube_mod, 'yt_dlp', fake_ydl_mod)
    monkeypatch.setattr(youtube_mod, 'get_yt_dlp', lambda: fake_ydl_mod)
    monkeypatch.setattr(youtube_mod, 'build_youtube_ydl_opts', lambda opts, *, cfg, for_download: opts)

    # is_check=True happens BEFORE override injection, while downloader may still be stream-gears
    yt_check = youtube_mod.YoutubeLive('主播YT', 'https://www.youtube.com/@chan/live')
    yt_check.downloader = 'stream-gears'
    assert asyncio.run(yt_check.acheck_stream(is_check=True)) is True
    assert yt_check.raw_stream_url is None
    assert yt_check.room_title == '主播YT'

    yt_dl = youtube_mod.YoutubeLive('主播YT', 'https://www.youtube.com/@chan/live')
    yt_dl.downloader = downloader_name
    assert asyncio.run(yt_dl.acheck_stream(is_check=False)) is expected_is_false_check

    if downloader_name in ('streamlink', 'sync-downloader'):
        with patch.object(download_mod.DownloadBase, 'download', return_value=True) as super_dl:
            assert yt_dl.download() is True
        super_dl.assert_called_once()
        assert yt_dl.raw_stream_url == 'https://www.youtube.com/watch?v=live_xyz'
    elif downloader_name == 'ytarchive':
        ok_proc = MagicMock()
        ok_proc.stdout.readline.return_value = b''
        ok_proc.returncode = 0
        ok_proc.poll.return_value = 0
        ok_proc.wait.return_value = 0
        with patch.object(youtube_mod.subprocess, 'Popen', return_value=ok_proc) as popen_mock:
            assert yt_dl.download() is True
        assert 'https://www.youtube.com/watch?v=live_xyz' in popen_mock.call_args.args[0]
    elif downloader_name == 'yt-dlp':
        assert yt_dl.download() is True
        assert download_calls == [['https://www.youtube.com/watch?v=live_xyz']]


# ---------------------------------------------------------------------------
# Issue #2: Idempotent truststore injection & early startup order
# ---------------------------------------------------------------------------

def test_inject_system_truststore_idempotent_and_exception_safe(monkeypatch, caplog):
    monkeypatch.setattr(biliup, '_truststore_injected', False)
    fake_inject = MagicMock()
    fake_ts = SimpleNamespace(inject_into_ssl=fake_inject, SSLContext=MagicMock())
    monkeypatch.setitem(sys.modules, 'truststore', fake_ts)

    assert biliup.inject_system_truststore() is True
    assert biliup.inject_system_truststore() is True
    assert biliup.inject_system_truststore() is True
    fake_inject.assert_called_once_with()

    # Exception fallback does not raise and logs warning
    monkeypatch.setattr(biliup, '_truststore_injected', False)
    failing_ts = SimpleNamespace(inject_into_ssl=MagicMock(side_effect=RuntimeError('boom')))
    monkeypatch.setitem(sys.modules, 'truststore', failing_ts)
    with caplog.at_level('WARNING', logger='biliup'):
        assert biliup.inject_system_truststore() is False
    assert biliup._truststore_injected is False
    assert any('注入系统根证书失败' in rec.message for rec in caplog.records)

    # Missing truststore module (ImportError) fallback
    monkeypatch.setattr(biliup, '_truststore_injected', False)
    monkeypatch.setitem(sys.modules, 'truststore', None)
    assert biliup.inject_system_truststore() is False


def test_main_injects_truststore_before_yt_dlp_override_and_util_calls_it(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    call_order = []

    monkeypatch.setattr(main_mod, 'inject_system_truststore', lambda: call_order.append('truststore') or True)
    import biliup.common.youtube_tools as yt_tools
    monkeypatch.setattr(yt_tools, 'activate_yt_dlp_override', lambda *a, **kw: call_order.append('yt_dlp_override'))
    monkeypatch.setattr(yt_tools, '_cleanup_managed_processes', MagicMock())
    monkeypatch.setattr(download_mod, 'recover_stale_mesio_tmp', MagicMock())

    import biliup.common.util as util_mod
    fake_client = MagicMock()

    async def _fake_aclose():
        call_order.append('client_aclose')

    fake_client.aclose = _fake_aclose
    monkeypatch.setattr(util_mod, 'client', fake_client)

    fake_em = MagicMock()
    monkeypatch.setattr(app_mod, 'event_manager', fake_em)

    async def fake_service(args):
        runner = MagicMock()
        runner.cleanup = MagicMock(return_value=asyncio.sleep(0))
        return runner

    class _ImmediateDetector:
        def __init__(self, *args, **kwargs):
            self.task = None

        async def astart(self):
            return None

        def stop(self):
            pass

    monkeypatch.setattr(web_mod, 'service', fake_service)
    monkeypatch.setattr(main_mod, 'AutoReload', _ImmediateDetector)

    try:
        asyncio.run(main_mod.main(SimpleNamespace(no_http=False)))
    finally:
        download_mod.reset_download_shutdown()
        if 'biliup.handler' in sys.modules:
            sys.modules['biliup.handler'].reset_upload_shutdown()

    assert call_order[:2] == ['truststore', 'yt_dlp_override']
    assert 'client_aclose' in call_order

    # biliup.common.util constructs an explicit SSLContext without monkey-patching global ssl at import time
    assert not hasattr(util_mod, 'inject_system_truststore')
    if util_mod.truststore is not None:
        assert isinstance(util_mod._ssl_context, util_mod.truststore.SSLContext)
    else:
        assert util_mod._ssl_context is True


# ---------------------------------------------------------------------------
# Issue #11: Download lifecycle, subprocess stop/kill, web PUT/DELETE, PDEATHSIG
# ---------------------------------------------------------------------------

def test_download_base_request_stop_cancels_retry_loop_and_clears_retryable(isolated_env):
    _, TestSession = isolated_env

    first_download_returned = threading.Event()

    class _FlakyDownloader(download_mod.DownloadBase):
        def __init__(self):
            super().__init__('retry_up', 'https://example.test/retry', suffix='flv')
            self.run_calls = 0
            self.danmaku_stopped = False

        async def acheck_stream(self, is_check=False):
            return True

        def download(self):
            self.run_calls += 1
            if self.run_calls == 1:
                first_download_returned.set()
                return False
            return True

    dl = _FlakyDownloader()
    fake_dm = MagicMock()
    dl.danmaku = fake_dm

    # Trigger stop while waiting in retry backoff (5s) -> must abort quickly without sleeping 5s
    def _stop_soon():
        first_download_returned.wait(timeout=5.0)
        time.sleep(0.05)
        downloader_mod.stop_active_download(dl.url, timeout=1.0)

    stopper = threading.Thread(target=_stop_soon, daemon=True)
    t0 = time.monotonic()
    with patch('biliup.engine.download.SessionLocal', TestSession):
        downloader_mod.register_active_download(dl.url, dl)
        try:
            stopper.start()
            info = _run_with_bg_loop(dl.start)
        finally:
            downloader_mod.unregister_active_download(dl.url, dl)
    elapsed = time.monotonic() - t0
    stopper.join(timeout=2)

    assert elapsed < 2.0
    assert dl.run_calls == 1
    assert dl._stop_event.is_set()
    assert dl._retryable_failure is False
    assert info['url'] == dl.url
    fake_dm.stop.assert_called_once()

    # Also verify run() itself does NOT mark _retryable_failure when stopped mid-download
    class _ActiveRunDL(download_mod.DownloadBase):
        async def acheck_stream(self, is_check=False):
            return True

        def download(self):
            self.request_stop(timeout=0.5)
            return False

    dl_mid = _ActiveRunDL('mid_up', 'https://example.test/mid', suffix='flv')
    with patch('biliup.engine.download.SessionLocal', TestSession):
        _run_with_bg_loop(dl_mid.start)
    assert dl_mid._stop_event.is_set()
    assert dl_mid._retryable_failure is False


def test_downloader_registry_identity_guard_and_stop_all(isolated_env):
    _, TestSession = isolated_env

    class _DummyDL(download_mod.DownloadBase):
        async def acheck_stream(self, is_check=False):
            return False

    dl1 = _DummyDL('u1', 'https://example.test/1', suffix='flv')
    dl2 = _DummyDL('u2', 'https://example.test/2', suffix='flv')
    downloader_mod.register_active_download(dl1.url, dl1)
    # Unregister with a different instance must NOT remove dl1
    downloader_mod.unregister_active_download(dl1.url, dl2)
    assert download_mod._active_downloads.get(dl1.url) is dl1

    downloader_mod.register_active_download(dl2.url, dl2)
    # Registry stays isolated from event_manager.context / config
    assert '_active_downloads' not in app_mod.context
    assert '_active_downloads' not in config.data

    stopped = downloader_mod.stop_all_active_downloads(timeout=1.0)
    assert stopped == 2
    assert dl1._stop_event.is_set()
    assert dl2._stop_event.is_set()

    # After stop_all_active_downloads(mark_shutdown=True), new registrations are rejected
    dl_blocked = _DummyDL('u3', 'https://example.test/3', suffix='flv')
    assert downloader_mod.register_active_download(dl_blocked.url, dl_blocked) is False
    assert dl_blocked._stop_event.is_set()
    with patch.object(downloader_mod.Plugin, 'download_plugins', []):
        with patch.object(downloader_mod.general, '__plugin__', _DummyDL):
            assert downloader_mod.download('blocked', 'https://example.test/blocked') is None

    # Resetting shutdown allows registrations again, while invalidated URL gen still rejects stale dispatches
    downloader_mod.reset_download_shutdown()
    gen_before = downloader_mod.get_url_generation('https://example.test/gen')
    downloader_mod.invalidate_download_url('https://example.test/gen')
    dl_stale = _DummyDL('stale', 'https://example.test/gen', suffix='flv')
    assert downloader_mod.register_active_download(dl_stale.url, dl_stale, expected_gen=gen_before) is False
    assert dl_stale._stop_event.is_set()

    # downloader.download registers and cleans up in finally
    class _QuickDL(download_mod.DownloadBase):
        def start(self):
            assert download_mod._active_downloads.get(self.url) is self
            return {'name': self.fname, 'url': self.url}

        async def acheck_stream(self, is_check=False):
            return False

    with patch.object(downloader_mod.Plugin, 'download_plugins', []):
        with patch.object(downloader_mod.general, '__plugin__', _QuickDL):
            res = downloader_mod.download('quick', 'https://example.test/quick')
    assert res == {'name': 'quick', 'url': 'https://example.test/quick'}
    assert 'https://example.test/quick' not in download_mod._active_downloads


def test_subprocess_registration_graceful_stop_and_kill_fallback(isolated_env):
    class _DummyDL(download_mod.DownloadBase):
        async def acheck_stream(self, is_check=False):
            return True

    dl = _DummyDL('proc_up', 'https://example.test/proc', suffix='flv')

    # Hung process: poll() stays None, wait(timeout) raises TimeoutExpired -> terminate then kill
    hung_proc = MagicMock()
    hung_proc.poll.return_value = None

    def _hung_wait(timeout=None):
        if timeout is not None and timeout <= 1.0:
            raise subprocess.TimeoutExpired(cmd='ffmpeg', timeout=timeout)
        return -9

    hung_proc.wait.side_effect = _hung_wait
    dl._register_proc(hung_proc)
    dl.request_stop(timeout=0.05)

    hung_proc.terminate.assert_called_once()
    hung_proc.kill.assert_called_once()
    dl._unregister_proc(hung_proc)
    assert dl._active_procs == {}

    # ffmpeg_download registers & unregisters both streamlink_proc and ffmpeg proc
    dl2 = _DummyDL('ff_up', 'https://example.test/ff', suffix='flv')
    dl2.raw_stream_url = 'https://cdn.example/live.m3u8'
    created_procs = []

    def _fake_popen(cmd, **kwargs):
        p = MagicMock()
        p.stdout.readline.return_value = b''
        p.stderr.readline.return_value = b''
        p.returncode = 1
        p.poll.return_value = 1
        p.__enter__.return_value = p
        p.__exit__.return_value = False
        created_procs.append((cmd[0], p))
        assert len(dl2._active_procs) >= 0
        return p

    with patch('biliup.engine.download.subprocess.Popen', side_effect=_fake_popen):
        dl2.ffmpeg_download(use_streamlink=True)
    assert [name for name, _ in created_procs] == ['streamlink', 'ffmpeg']
    assert dl2._active_procs == {}

    # ffmpeg_segment_download registers & unregisters proc
    dl2.is_download = True
    with patch('biliup.engine.download.subprocess.Popen', side_effect=_fake_popen):
        dl2.ffmpeg_segment_download()
    assert dl2._active_procs == {}

    # YoutubeLive ytarchive registers & unregisters proc and respects _stop_event
    yt_live = youtube_mod.YoutubeLive('yt_up', 'https://www.youtube.com/@chan/live')
    yt_live.downloader = 'ytarchive'
    yt_live._YoutubeLive__webpage_url = 'https://www.youtube.com/watch?v=1'
    yt_q = queue.Queue()
    yt_started = threading.Event()

    class _FakeYtarchiveProc:
        def __init__(self):
            self.returncode = None
            self.terminated = False
            self.stdout = self

        def readline(self):
            yt_started.set()
            return yt_q.get()

        def close(self):
            yt_q.put(b'')

        def poll(self):
            return self.returncode

        def terminate(self):
            self.terminated = True
            self.returncode = -15
            yt_q.put(b'')

        def kill(self):
            self.returncode = -9
            yt_q.put(b'')

        def wait(self, timeout=None):
            if self.returncode is None:
                self.returncode = 0
            return self.returncode

    yt_proc = _FakeYtarchiveProc()

    def _stop_yt():
        assert yt_started.wait(timeout=2.0)
        yt_live.request_stop(timeout=0.5)

    yt_stopper = threading.Thread(target=_stop_yt, daemon=True)
    with patch.object(youtube_mod.subprocess, 'Popen', return_value=yt_proc):
        yt_stopper.start()
        assert yt_live.download() is False
    yt_stopper.join(timeout=2)
    assert yt_proc.terminated is True
    assert yt_live._active_procs == {}


def test_mesio_download_stops_immediately_on_request_stop(isolated_env):
    _, TestSession = isolated_env

    class _DummyMesio(download_mod.DownloadBase):
        async def acheck_stream(self, is_check=False):
            return True

    for os_name, expected_sig in [('nt', getattr(signal, 'CTRL_BREAK_EVENT', 1)), ('posix', signal.SIGTERM)]:
        dl = _DummyMesio(f'mesio_{os_name}', f'https://example.test/mesio_{os_name}', suffix='flv')
        dl.raw_stream_url = 'https://cdn.example/live.flv'
        dl.filename_prefix = f'mesio_stop_{os_name}'
        with TestSession() as db:
            from biliup.database.db import add_stream_info
            dl.database_row_id = add_stream_info(db, dl.fname, dl.url, time.localtime())

        observed_signals = []
        proc_started = threading.Event()

        class _FakeMesioProc:
            def __init__(self, cmd):
                self.cmd = cmd
                self.pid = 42424
                self.returncode = None
                self._q = queue.Queue()
                self._q.put(b'started\n')
                self.stdout = self

            def readline(self):
                return self._q.get()

            def close(self):
                self._q.put(b'')

            def poll(self):
                return self.returncode

            def send_signal(self, sig):
                observed_signals.append(sig)
                self.returncode = 0
                self._q.put(b'')

            def terminate(self):
                self.returncode = 0
                self._q.put(b'')

            def kill(self):
                self.returncode = -9
                self._q.put(b'')

            def wait(self, timeout=None):
                if self.returncode is None:
                    self.returncode = 0
                return self.returncode

        def _fake_popen(cmd, **kwargs):
            proc = _FakeMesioProc(cmd)
            proc_started.set()
            return proc

        def _trigger_stop():
            assert proc_started.wait(timeout=2.0)
            time.sleep(0.05)
            dl.request_stop(timeout=2.0)

        t = threading.Thread(target=_trigger_stop, daemon=True)
        t.start()
        t0 = time.monotonic()
        with patch('biliup.engine.download.SessionLocal', TestSession), \
                patch('biliup.engine.download.os.name', os_name), \
                patch('biliup.engine.download.subprocess.Popen', side_effect=_fake_popen), \
                patch.object(dl, 'ffmpeg_download', side_effect=AssertionError('must not fallback to ffmpeg')):
            ret = dl.mesio_download('/usr/bin/mesio')
        elapsed = time.monotonic() - t0
        t.join(timeout=2)

        assert ret is False
        assert elapsed < 1.5
        assert observed_signals == [expected_sig]
        assert dl._active_procs == {}
        assert not os.path.exists('.mesio_tmp')


def test_web_delete_and_put_streamer_stop_semantics(isolated_env):
    _, TestSession = isolated_env

    async def _run():
        fake_pi = MagicMock()
        app_mod.context['PluginInfo'] = fake_pi

        with TestSession() as db:
            db.add(Configuration(key='config', value=json.dumps({'lines': 'AUTO'})))
            tpl1 = UploadStreamers(template_name='tpl1', title='T1', tags=['a'], uploader='biliup-rs')
            tpl2 = UploadStreamers(template_name='tpl2', title='T2', tags=['b'], uploader='bili_web')
            db.add_all([tpl1, tpl2])
            db.flush()
            ls = LiveStreamers(
                remark='up_alpha',
                url='https://live.test/alpha',
                format='flv',
                override={'downloader': 'ffmpeg', 'uploader': 'biliup-rs'},
                upload_streamers_id=tpl1.id,
            )
            db.add(ls)
            db.commit()
            ls_id = ls.id
            tpl2_id = tpl2.id
            config.load_from_db(db)

        app = web.Application()
        app.add_routes(web_mod.routes)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            with patch.object(web_mod, 'SessionLocal', TestSession), \
                    patch.object(downloader_mod, 'stop_active_download') as mock_stop:
                # 1. Non-stream-affecting PUT (remark, upload_id, postprocessor, non-stream override) -> NO stop
                resp_non_stream = await client.put('/v1/streamers', json={
                    'id': ls_id,
                    'remark': 'up_alpha_renamed',
                    'url': 'https://live.test/alpha',
                    'format': 'flv',
                    'upload_id': tpl2_id,
                    'postprocessor': [{'run': 'echo done'}],
                    'override': {'downloader': 'ffmpeg', 'uploader': 'bili_web', 'filtering_threshold': 10},
                })
                assert resp_non_stream.status == 200
                mock_stop.assert_not_called()

                # 2. Stream-affecting PUT: override.downloader changed -> MUST stop old_url
                resp_dl_change = await client.put('/v1/streamers', json={
                    'id': ls_id,
                    'remark': 'up_alpha_renamed',
                    'url': 'https://live.test/alpha',
                    'format': 'flv',
                    'upload_id': tpl2_id,
                    'override': {'downloader': 'mesio', 'uploader': 'bili_web'},
                })
                assert resp_dl_change.status == 200
                mock_stop.assert_called_once_with('https://live.test/alpha')
                mock_stop.reset_mock()

                # 3. Stream-affecting PUT: format changed -> MUST stop old_url
                resp_fmt_change = await client.put('/v1/streamers', json={
                    'id': ls_id,
                    'remark': 'up_alpha_renamed',
                    'url': 'https://live.test/alpha',
                    'format': 'mp4',
                    'upload_id': tpl2_id,
                    'override': {'downloader': 'mesio', 'uploader': 'bili_web'},
                })
                assert resp_fmt_change.status == 200
                mock_stop.assert_called_once_with('https://live.test/alpha')
                mock_stop.reset_mock()

                # 4. Stream-affecting PUT: url changed -> MUST stop old_url
                resp_url_change = await client.put('/v1/streamers', json={
                    'id': ls_id,
                    'remark': 'up_alpha_renamed',
                    'url': 'https://live.test/alpha_new',
                    'format': 'mp4',
                    'upload_id': tpl2_id,
                    'override': {'downloader': 'mesio', 'uploader': 'bili_web'},
                })
                assert resp_url_change.status == 200
                mock_stop.assert_called_once_with('https://live.test/alpha')
                mock_stop.reset_mock()

                # 5. DELETE /v1/streamers/{id} -> deletes PluginInfo and stops active download
                resp_del = await client.delete(f'/v1/streamers/{ls_id}')
                assert resp_del.status == 200
                fake_pi.delete.assert_called_with('https://live.test/alpha_new')
                mock_stop.assert_called_once_with('https://live.test/alpha_new')

            # 6. End-to-end: DELETE /v1/streamers/{id} stops a live retry loop registered via downloader.download
            with TestSession() as db:
                ls2 = LiveStreamers(remark='up_live_loop', url='https://live.test/loop')
                db.add(ls2)
                db.commit()
                ls2_id = ls2.id
                config.load_from_db(db)

            loop_started = threading.Event()

            class _LoopingDL(download_mod.DownloadBase):
                async def acheck_stream(self, is_check=False):
                    return True

                def download(self):
                    loop_started.set()
                    return False

            bg_loop = asyncio.new_event_loop()
            bg_thread = threading.Thread(target=bg_loop.run_forever, daemon=True)
            bg_thread.start()
            worker_result = {}

            def _run_dl():
                with patch.object(download_mod, 'loop', bg_loop), \
                        patch('biliup.engine.download.SessionLocal', TestSession), \
                        patch.object(downloader_mod.Plugin, 'download_plugins', []), \
                        patch.object(downloader_mod.general, '__plugin__', _LoopingDL):
                    worker_result['info'] = downloader_mod.download('up_live_loop', 'https://live.test/loop')

            dl_thread = threading.Thread(target=_run_dl, daemon=True)
            try:
                with patch.object(web_mod, 'SessionLocal', TestSession):
                    dl_thread.start()
                    assert loop_started.wait(timeout=3.0)
                    time.sleep(0.05)
                    t0 = time.monotonic()
                    resp_del2 = await client.delete(f'/v1/streamers/{ls2_id}')
                    assert resp_del2.status == 200
                    dl_thread.join(timeout=3.0)
                    assert not dl_thread.is_alive()
                    assert time.monotonic() - t0 < 3.0
                    assert 'https://live.test/loop' not in download_mod._active_downloads
                    assert worker_result['info']['url'] == 'https://live.test/loop'
            finally:
                bg_loop.call_soon_threadsafe(bg_loop.stop)
                bg_thread.join(timeout=2)
                bg_loop.close()
        finally:
            await client.close()

    asyncio.run(_run())


def test_build_pdeathsig_preexec_fn_linux_and_non_linux(monkeypatch):
    # Non-Linux platforms safely degrade to None
    for plat in ('win32', 'darwin'):
        monkeypatch.setattr(tools_mod.sys, 'platform', plat)
        assert tools_mod._build_pdeathsig_preexec_fn() is None

    # Linux resolves ctypes.CDLL(None).prctl before returning preexec_fn
    monkeypatch.setattr(tools_mod.sys, 'platform', 'linux')
    fake_prctl = MagicMock(return_value=0)
    fake_libc = SimpleNamespace(prctl=fake_prctl)
    cdll_calls = []

    def _fake_cdll(name):
        cdll_calls.append(name)
        return fake_libc

    monkeypatch.setattr(tools_mod.ctypes, 'CDLL', _fake_cdll)
    monkeypatch.setattr(tools_mod.os, 'getpid', lambda: 2000)
    monkeypatch.setattr(tools_mod.os, 'getppid', lambda: 2000)
    kill_mock = MagicMock()
    monkeypatch.setattr(tools_mod.os, 'kill', kill_mock)

    preexec = tools_mod._build_pdeathsig_preexec_fn(signal.SIGTERM)
    assert callable(preexec)
    assert cdll_calls == [None]
    fake_prctl.assert_not_called()

    # Same parent PID -> prctl invoked with 5-arg ABI, os.kill not invoked
    preexec()
    assert len(fake_prctl.argtypes) == 5
    fake_prctl.assert_called_once_with(1, int(signal.SIGTERM), 0, 0, 0)
    kill_mock.assert_not_called()

    # Parent died before prctl (ppid changed) -> self-kill immediately
    monkeypatch.setattr(tools_mod.os, 'getppid', lambda: 1)
    monkeypatch.setattr(tools_mod.os, 'getpid', lambda: 2001)
    preexec()
    kill_mock.assert_called_once_with(2001, int(signal.SIGTERM))

    # Graceful fallback if CDLL fails on Linux
    monkeypatch.setattr(tools_mod.ctypes, 'CDLL', MagicMock(side_effect=OSError('no libc')))
    assert tools_mod._build_pdeathsig_preexec_fn() is None


def test_downloaders_attach_pdeathsig_preexec_fn_when_provided(isolated_env, monkeypatch):
    _, TestSession = isolated_env
    sentinel_preexec = lambda: None

    class _DummyDL(download_mod.DownloadBase):
        async def acheck_stream(self, is_check=False):
            return True

    dl = _DummyDL('pd_up', 'https://example.test/pd', suffix='flv')
    dl.raw_stream_url = 'https://cdn.example/live.m3u8'
    popen_kwargs_list = []

    def _capture_popen(cmd, **kwargs):
        popen_kwargs_list.append((cmd[0], kwargs.get('preexec_fn')))
        p = MagicMock()
        p.stdout.readline.return_value = b''
        p.stderr.readline.return_value = b''
        p.returncode = 0
        p.poll.return_value = 0
        p.wait.return_value = 0
        p.__enter__.return_value = p
        p.__exit__.return_value = False
        return p

    with patch('biliup.engine.download._build_pdeathsig_preexec_fn', return_value=sentinel_preexec), \
            patch('biliup.engine.download.subprocess.Popen', side_effect=_capture_popen):
        dl.ffmpeg_download(use_streamlink=True)
        dl.ffmpeg_segment_download()

    with patch('biliup.plugins.youtube._build_pdeathsig_preexec_fn', return_value=sentinel_preexec), \
            patch.object(youtube_mod.subprocess, 'Popen', side_effect=_capture_popen):
        yt_live = youtube_mod.YoutubeLive('yt_pd', 'https://www.youtube.com/@chan/live')
        yt_live.downloader = 'ytarchive'
        yt_live._YoutubeLive__webpage_url = 'https://www.youtube.com/watch?v=1'
        yt_live.download()

    assert popen_kwargs_list == [
        ('streamlink', sentinel_preexec),
        ('ffmpeg', sentinel_preexec),
        ('ffmpeg', sentinel_preexec),
        ('ytarchive', sentinel_preexec),
    ]


def test_ytarchive_timeout_expired_cleans_zero_byte_fragment(isolated_env, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    zero_out = tmp_path / 'yt_timeout_zero.mp4'
    nonzero_out = tmp_path / 'yt_timeout_small.mp4'

    class _HangingYtarchiveProc:
        def __init__(self, out_path, payload: bytes, trigger_disk_full: bool = False, yt_inst=None):
            self._out_path = out_path
            self._payload = payload
            self._trigger_disk_full = trigger_disk_full
            self._yt_inst = yt_inst
            self.returncode = None
            self.terminated = False
            self.killed = False
            self.stdout = self
            self._wait_calls = 0

        def readline(self):
            # 模拟写出文件后 stdout 提前结束，随后 wait(timeout=20) 超时
            with open(self._out_path, 'wb') as f:
                f.write(self._payload)
            if self._trigger_disk_full and self._yt_inst is not None:
                self._yt_inst._disk_full_triggered = True
            return b''

        def close(self):
            pass

        def poll(self):
            return self.returncode

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.killed = True
            self.returncode = -9

        def wait(self, timeout=None):
            self._wait_calls += 1
            if self._wait_calls <= 2:
                raise subprocess.TimeoutExpired(cmd='ytarchive', timeout=timeout or 20)
            self.returncode = -9
            return self.returncode

    # Case 1: TimeoutExpired 后强杀进程，0 字节残片必须在 finally 中被清理
    yt1 = youtube_mod.YoutubeLive('yt_to1', 'https://www.youtube.com/@chan/live', suffix='mp4')
    yt1.downloader = 'ytarchive'
    yt1._YoutubeLive__webpage_url = 'https://www.youtube.com/watch?v=to1'
    yt1.gen_download_filename = lambda is_fmt=False: str(tmp_path / 'yt_timeout_zero')
    proc1 = _HangingYtarchiveProc(zero_out, b'')

    with patch.object(youtube_mod.subprocess, 'Popen', return_value=proc1):
        ok1 = yt1.download()

    assert ok1 is False
    assert proc1.terminated is True
    assert proc1.killed is True
    assert not zero_out.exists()

    # Case 2: 非满盘 TimeoutExpired 下的非空小文件不误删；满盘 TimeoutExpired 下小于阈值的残片被删除
    yt2 = youtube_mod.YoutubeLive('yt_to2', 'https://www.youtube.com/@chan/live', suffix='mp4')
    yt2.downloader = 'ytarchive'
    yt2._YoutubeLive__webpage_url = 'https://www.youtube.com/watch?v=to2'
    yt2.gen_download_filename = lambda is_fmt=False: str(tmp_path / 'yt_timeout_small')
    proc2 = _HangingYtarchiveProc(nonzero_out, b'DATA' * 4, trigger_disk_full=False)

    with patch.object(youtube_mod.subprocess, 'Popen', return_value=proc2):
        ok2 = yt2.download()
    assert ok2 is False
    assert nonzero_out.exists()

    proc3 = _HangingYtarchiveProc(nonzero_out, b'DATA' * 4, trigger_disk_full=True, yt_inst=yt2)
    with patch.object(youtube_mod.subprocess, 'Popen', return_value=proc3):
        ok3 = yt2.download()
    assert ok3 is False
    assert not nonzero_out.exists()
