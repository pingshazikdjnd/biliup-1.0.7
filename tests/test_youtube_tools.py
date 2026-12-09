import asyncio
import hashlib
import io
import json
import logging
import os
import stat
import sys
import tarfile
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from biliup.common import youtube_tools as yt


def _make_zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _reset_youtube_tools_state(tmp_path, monkeypatch):
    monkeypatch.setenv(yt.DEFAULT_TOOLS_DIR_ENV, str(tmp_path / 'youtube_tools'))
    monkeypatch.setattr(yt, '_last_logged_signature', None)
    monkeypatch.setattr(yt, '_cached_builtin_yt_dlp_version', None)
    monkeypatch.setattr(yt, '_cached_builtin_ejs_version', None)
    monkeypatch.setattr(yt, '_pending_yt_dlp_reload', False)
    yt._binary_version_cache.clear()
    orig_sys_path = list(sys.path)
    orig_meta_path = list(sys.meta_path)
    orig_active = yt._active_override_path
    orig_finder = yt._active_override_finder
    yield
    yt._cleanup_managed_processes()
    yt._set_override_sys_path(None)
    sys.path[:] = orig_sys_path
    sys.meta_path[:] = orig_meta_path
    yt._active_override_path = orig_active
    yt._active_override_finder = orig_finder
    yt._binary_version_cache.clear()


def test_safe_extract_zip_blocks_traversal_and_symlinks(tmp_path):
    bad_zip = tmp_path / 'bad.zip'
    bad_zip.write_bytes(_make_zip_bytes({'../escape.txt': b'nope'}))
    with pytest.raises(ValueError, match='不安全'):
        yt._safe_extract_zip(bad_zip, tmp_path / 'out')

    sym_zip = tmp_path / 'sym.zip'
    with zipfile.ZipFile(sym_zip, 'w') as zf:
        info = zipfile.ZipInfo('link')
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, '/etc/passwd')
    with pytest.raises(ValueError, match='符号链接'):
        yt._safe_extract_zip(sym_zip, tmp_path / 'out2')


def test_safe_extract_tar_blocks_symlinks_hardlinks_and_traversal(tmp_path):
    sym_tar = tmp_path / 'sym.tar.gz'
    with tarfile.open(sym_tar, 'w:gz') as tf:
        info = tarfile.TarInfo('sub')
        info.type = tarfile.SYMTYPE
        info.linkname = '/etc'
        tf.addfile(info)
    with pytest.raises(ValueError, match='链接'):
        yt._safe_extract_tar(sym_tar, tmp_path / 'out_sym')

    lnk_tar = tmp_path / 'lnk.tar.gz'
    with tarfile.open(lnk_tar, 'w:gz') as tf:
        info = tarfile.TarInfo('hard')
        info.type = tarfile.LNKTYPE
        info.linkname = '/etc/passwd'
        tf.addfile(info)
    with pytest.raises(ValueError, match='链接'):
        yt._safe_extract_tar(lnk_tar, tmp_path / 'out_lnk')

    trav_tar = tmp_path / 'trav.tar.gz'
    with tarfile.open(trav_tar, 'w:gz') as tf:
        data = b'bad'
        info = tarfile.TarInfo('../evil.txt')
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    with pytest.raises(ValueError, match='不安全'):
        yt._safe_extract_tar(trav_tar, tmp_path / 'out_trav')


def test_yt_dlp_override_installs_meta_path_finder_and_cleans_obsolete(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    override_dir = tools_dir / 'yt-dlp'
    (override_dir / 'yt_dlp').mkdir(parents=True)
    (override_dir / 'yt_dlp' / '__init__.py').write_text('# fake\n', encoding='utf-8')
    yt._write_manifest(
        override_dir / 'manifest.json',
        {'yt_dlp_version': '2026.12.20', 'yt_dlp_ejs_version': '0.9.1'},
    )

    # Override newer than builtin -> MetaPathFinder installed at sys.meta_path[0] (ahead of PyiFrozenImporter)
    monkeypatch.setattr(yt, 'get_builtin_yt_dlp_version', lambda tools_dir=None: '2026.12.06')
    monkeypatch.setattr(yt, 'get_builtin_ejs_version', lambda tools_dir=None: '0.9.0')
    state = yt.activate_yt_dlp_override(tools_dir)
    assert state['source'] == 'override'
    assert state['current_version'] == '2026.12.20'
    assert str(override_dir.resolve()) == sys.path[0]
    assert isinstance(sys.meta_path[0], yt._YtDlpOverrideFinder)
    assert sys.meta_path[0].override_dir == str(override_dir.resolve())

    # New biliup release ships builtin >= override -> removes finder & cleans obsolete override dir
    monkeypatch.setattr(yt, 'get_builtin_yt_dlp_version', lambda tools_dir=None: '2026.12.20')
    monkeypatch.setattr(yt, 'get_builtin_ejs_version', lambda tools_dir=None: '0.9.1')
    state2 = yt.activate_yt_dlp_override(tools_dir)
    assert state2['source'] == 'builtin'
    assert state2['current_version'] == '2026.12.20'
    assert not override_dir.exists()
    assert str(override_dir.resolve()) not in sys.path
    assert not any(isinstance(f, yt._YtDlpOverrideFinder) for f in sys.meta_path)


def test_check_update_deferred_and_idle_hot_reload_cleans_plugin_finder(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    monkeypatch.setattr(yt, 'get_builtin_yt_dlp_version', lambda tools_dir=None: '2026.12.06')
    monkeypatch.setattr(yt, 'get_builtin_ejs_version', lambda tools_dir=None: '0.9.0')

    yt_whl = _make_zip_bytes({
        'yt_dlp/__init__.py': b'__version__ = "2026.12.25"\n',
        'yt_dlp/version.py': b'__version__ = "2026.12.25"\n',
    })
    ejs_whl = _make_zip_bytes({
        'yt_dlp_ejs/__init__.py': b'__version__ = "0.9.2"\n',
    })
    yt_sha = hashlib.sha256(yt_whl).hexdigest()
    ejs_sha = hashlib.sha256(ejs_whl).hexdigest()

    yt_meta = {
        'info': {
            'version': '2026.12.25',
            'requires_dist': ["yt-dlp-ejs==0.9.2; extra == 'default'"],
        },
        'urls': [
            {
                'packagetype': 'bdist_wheel',
                'filename': 'yt_dlp-2026.12.25-py3-none-any.whl',
                'url': 'https://files.pythonhosted.org/yt_dlp.whl',
                'digests': {'sha256': yt_sha},
            }
        ],
    }
    ejs_meta = {
        'info': {'version': '0.9.2'},
        'urls': [
            {
                'packagetype': 'bdist_wheel',
                'filename': 'yt_dlp_ejs-0.9.2-py3-none-any.whl',
                'url': 'https://files.pythonhosted.org/yt_dlp_ejs.whl',
                'digests': {'sha256': ejs_sha},
            }
        ],
    }

    class FakeResp:
        def __init__(self, json_data=None, content=b''):
            self._json = json_data
            self._content = content
            self.status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return self._json

        def iter_content(self, chunk_size=65536):
            yield self._content

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            if url == yt.PYPI_YT_DLP_URL:
                return FakeResp(json_data=yt_meta)
            if 'yt-dlp-ejs/0.9.2/json' in url:
                return FakeResp(json_data=ejs_meta)
            if url.endswith('yt_dlp.whl'):
                return FakeResp(content=yt_whl)
            if url.endswith('yt_dlp_ejs.whl'):
                return FakeResp(content=ejs_whl)
            raise AssertionError(f'unexpected url: {url}')

    monkeypatch.setattr(yt, '_build_requests_session', lambda proxy=None: FakeSession())

    check = yt.check_yt_dlp_update({}, tools_dir=tools_dir)
    assert check['has_update'] is True
    assert check['latest_version'] == '2026.12.25'
    assert check['latest_ejs_version'] == '0.9.2'

    # Simulate stale yt_dlp PluginFinder in sys.meta_path
    class PluginFinder:
        pass

    PluginFinder.__module__ = 'yt_dlp.plugins'
    stale_finder = PluginFinder()
    sys.meta_path.append(stale_finder)

    # While a job is active, update defers reload and sets _pending_yt_dlp_reload
    with yt.track_yt_dlp_job():
        res = yt.update_yt_dlp({}, tools_dir=tools_dir)
        assert res['updated'] is True
        assert res['reloaded'] is False
        assert yt._pending_yt_dlp_reload is True
        assert stale_finder in sys.meta_path

    # Exiting the last active job automatically flushes the deferred reload and cleans PluginFinder!
    assert yt._pending_yt_dlp_reload is False
    assert stale_finder not in sys.meta_path
    assert (tools_dir / 'yt-dlp' / 'yt_dlp' / '__init__.py').is_file()
    assert (tools_dir / 'yt-dlp' / 'yt_dlp_ejs' / '__init__.py').is_file()

    # Idle update reloads immediately
    res_idle = yt.update_yt_dlp({}, tools_dir=tools_dir)
    assert res_idle['updated'] is True
    assert res_idle['reloaded'] is True


def test_validation_guards_proxy_mirror_and_custom_runtime_path(tmp_path, monkeypatch, caplog):
    with pytest.raises(ValueError, match='代理地址格式无效'):
        yt.validate_proxy_url('ftp://127.0.0.1:21')
    with pytest.raises(ValueError, match='代理地址格式无效'):
        yt.validate_proxy_url('file:///etc/passwd')
    with pytest.raises(ValueError, match='端口号无效'):
        yt.validate_proxy_url('http://127.0.0.1:99999')
    with pytest.raises(ValueError, match='端口号无效'):
        yt.validate_proxy_url('http://127.0.0.1:0')
    assert yt.validate_proxy_url('socks5h://127.0.0.1:10808') == 'socks5h://127.0.0.1:10808'

    # Malformed / out-of-range PO Token ports must degrade cleanly without raising
    for bad_url in ('http://127.0.0.1:99999', '0.0.0.0:abc', 'http://127.0.0.1:0'):
        bad_pot = yt.ensure_pot_provider(
            {'youtube_pot_provider': 'external', 'youtube_pot_server_url': bad_url},
            tools_dir=tmp_path / 'youtube_tools',
        )
        assert bad_pot.available is False
        assert '端口号无效' in bad_pot.error

    # Windows-style separators stripped on all platforms
    assert yt._sanitize_filename(r'..\..\bgutil-pot.exe') == 'bgutil-pot.exe'

    with pytest.raises(ValueError, match='http:// 或 https://'):
        yt._normalize_mirror_url('https://github.com/a/b', 'javascript://evil')

    # Arbitrary non-runtime binary must NOT be executed
    fake_sh = tmp_path / 'evil.exe'
    fake_sh.write_bytes(b'not-a-js-runtime')
    probed = []
    monkeypatch.setattr(yt, '_probe_binary_version', lambda path, args=None: (probed.append(path), 'v1')[1])
    monkeypatch.setattr(yt, '_find_system_binary', lambda name: None)
    with caplog.at_level(logging.WARNING, logger='biliup'):
        info = yt.ensure_js_runtime(
            {'youtube_ejs_runtime': 'node', 'youtube_js_runtime_path': str(fake_sh)},
            tools_dir=tmp_path / 'youtube_tools',
        )
    assert info is None
    assert probed == []
    assert '文件名不受支持' in caplog.text


def test_match_bgutil_rs_asset_name_skips_shared_libs(monkeypatch):
    monkeypatch.setattr(yt.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(yt.platform, 'machine', lambda: 'x86_64')
    assets = [
        {'name': 'libbgutil_pot_linux_x86_64.so', 'browser_download_url': 'https://github.com/x/lib.so'},
        {'name': 'bgutil-pot-linux-x86_64.sha256', 'browser_download_url': 'https://github.com/x/bin.sha256'},
        {'name': 'bgutil-pot-linux-x86_64', 'browser_download_url': 'https://github.com/x/bin'},
    ]
    name, url = yt._match_bgutil_rs_asset_name(assets)
    assert name == 'bgutil-pot-linux-x86_64'
    assert url == 'https://github.com/x/bin'


def test_js_runtime_reuses_host_node_without_downloading(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    monkeypatch.setattr(yt, '_find_system_binary', lambda name: '/usr/bin/node' if name == 'node' else None)
    monkeypatch.setattr(yt, '_probe_binary_version', lambda path, args=None: 'v22.12.0')
    download_called = False

    def _fail_dl(*args, **kwargs):
        nonlocal download_called
        download_called = True
        raise AssertionError('should not download deno when host node exists')

    monkeypatch.setattr(yt, '_download_file', _fail_dl)

    info = yt.ensure_js_runtime({'youtube_ejs_runtime': 'auto'}, tools_dir=tools_dir)
    assert info is not None
    assert info.name == 'node'
    assert info.path == '/usr/bin/node'
    assert info.source == 'system'
    assert info.downloaded is False
    assert download_called is False


def test_js_runtime_downloads_deno_into_tools_dir_with_mirror(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    monkeypatch.setattr(yt, '_find_system_binary', lambda name: None)
    monkeypatch.setattr(yt, '_probe_binary_version', lambda path, args=None: 'deno 2.9.8')
    exe_name = 'deno.exe' if os.name == 'nt' else 'deno'
    deno_zip = _make_zip_bytes({exe_name: b'fake-deno-binary'})
    seen_urls = []

    def _fake_download(url, dest, proxy=None, expected_sha256=None, timeout=120):
        seen_urls.append((url, proxy))
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(deno_zip)
        return dest

    monkeypatch.setattr(yt, '_download_file', _fake_download)

    info = yt.ensure_js_runtime(
        {
            'youtube_ejs_runtime': 'auto',
            'youtube_github_mirror': 'https://gh-proxy.com',
            'youtube_tool_proxy': 'http://127.0.0.1:7890',
        },
        tools_dir=tools_dir,
    )
    assert info is not None
    assert info.name == 'deno'
    assert info.source == 'managed'
    assert info.downloaded is True
    assert Path(info.path).is_file()
    assert str((tools_dir / 'deno').resolve()) in info.path
    assert seen_urls[0][0].startswith('https://gh-proxy.com/https://github.com/denoland/deno/')
    assert seen_urls[0][1] == 'http://127.0.0.1:7890'


def test_js_runtime_node_mode_never_auto_downloads(tmp_path, monkeypatch, caplog):
    tools_dir = tmp_path / 'youtube_tools'
    monkeypatch.setattr(yt, '_find_system_binary', lambda name: None)
    with caplog.at_level(logging.WARNING, logger='biliup'):
        info = yt.ensure_js_runtime({'youtube_ejs_runtime': 'node'}, tools_dir=tools_dir)
    assert info is None
    assert '未在系统环境中检测到 node 或 bun' in caplog.text


def test_build_youtube_ydl_opts_none_disables_pot_and_logs_on_download(tmp_path, monkeypatch, caplog):
    tools_dir = tmp_path / 'youtube_tools'
    monkeypatch.setattr(yt, '_find_system_binary', lambda name: '/usr/local/bin/deno' if name == 'deno' else None)
    monkeypatch.setattr(yt, '_probe_binary_version', lambda path, args=None: 'deno 2.9.8')

    with caplog.at_level(logging.INFO, logger='biliup'):
        opts = yt.build_youtube_ydl_opts(
            {'format': 'best'},
            cfg={
                'youtube_ejs_runtime': 'auto',
                'youtube_ejs_remote_components': True,
                'youtube_pot_provider': 'none',
            },
            for_download=True,
            tools_dir=tools_dir,
        )

    assert opts['js_runtimes'] == {'deno': {'path': '/usr/local/bin/deno'}}
    assert opts['remote_components'] == ['ejs:github']
    assert opts['extractor_args'] == {'youtube': {'fetch_pot': ['never']}}
    assert '复用系统环境' in caplog.text
    assert 'PO Token: 未启用' in caplog.text

    # Explicit None for youtube_ejs_remote_components still defaults to enabled
    opts_none_remote = yt.build_youtube_ydl_opts(
        {},
        cfg={'youtube_ejs_runtime': 'none', 'youtube_ejs_remote_components': None, 'youtube_pot_provider': 'none'},
        for_download=False,
        tools_dir=tools_dir,
    )
    assert opts_none_remote['remote_components'] == ['ejs:github']


def test_pot_provider_bgutil_rs_lifecycle_port_change_and_timeout_cleanup(tmp_path, monkeypatch, caplog):
    tools_dir = tmp_path / 'youtube_tools'
    monkeypatch.setattr(yt, '_find_system_binary', lambda name: '/usr/local/bin/deno' if name == 'deno' else None)
    monkeypatch.setattr(yt, '_probe_binary_version', lambda path, args=None: 'deno 2.9.8')

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            resp = MagicMock()
            resp.status_code = 404
            return resp

    monkeypatch.setattr(yt, '_build_requests_session', lambda proxy=None: FakeSession())

    def _fake_download(url, dest, proxy=None, expected_sha256=None, timeout=120):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b'fake-bgutil-rs-binary')
        return dest

    monkeypatch.setattr(yt, '_download_file', _fake_download)

    procs = []

    def _make_proc(pid):
        p = MagicMock()
        p.pid = pid
        p.poll.return_value = None
        return p

    spawned_cmds = []

    def _fake_popen(cmd, **kwargs):
        spawned_cmds.append(cmd)
        p = _make_proc(43210 + len(procs))
        procs.append(p)
        return p

    monkeypatch.setattr(yt.subprocess, 'Popen', _fake_popen)

    # Start on 0.0.0.0:4416 -> client URL maps to 127.0.0.1:4416
    ping_state = {'ready': False}

    def _fake_ping(url, timeout=2.0):
        return (True, '0.1.5') if ping_state['ready'] else (False, '')

    monkeypatch.setattr(yt, '_ping_pot_server', _fake_ping)

    def _fake_wait(url, proc, timeout=20.0):
        ping_state['ready'] = True
        return True, '0.1.5'

    monkeypatch.setattr(yt, '_wait_for_pot_server', _fake_wait)

    with caplog.at_level(logging.INFO, logger='biliup'):
        opts = yt.build_youtube_ydl_opts(
            {'format': 'best'},
            cfg={
                'youtube_ejs_runtime': 'auto',
                'youtube_pot_provider': 'bgutil-rs',
                'youtube_pot_server_url': '0.0.0.0:4416',
            },
            for_download=True,
            tools_dir=tools_dir,
        )

    assert opts['extractor_args'] == {'youtubepot-bgutilhttp': {'base_url': ['http://127.0.0.1:4416']}}
    assert spawned_cmds[0][-4:] == ['--host', '0.0.0.0', '--port', '4416']
    assert '正在下载 PO Token 服务' in caplog.text
    assert '已启动 PO Token 服务 (bgutil-rs' in caplog.text

    # Changing port to 4417 MUST terminate first process before starting second
    ping_state['ready'] = False
    info2 = yt.ensure_pot_provider(
        {'youtube_pot_provider': 'bgutil-rs', 'youtube_pot_server_url': 'http://127.0.0.1:4417'},
        tools_dir=tools_dir,
    )
    assert info2.available is True
    procs[0].terminate.assert_called_once()

    # Switching to 'none' MUST terminate the running managed process
    info_none = yt.ensure_pot_provider({'youtube_pot_provider': 'none'}, tools_dir=tools_dir)
    assert info_none.provider == 'none'
    procs[1].terminate.assert_called_once()

    # Startup timeout MUST terminate the hung process immediately
    ping_state['ready'] = False
    monkeypatch.setattr(yt, '_wait_for_pot_server', lambda url, proc, timeout=20.0: (False, ''))
    info_timeout = yt.ensure_pot_provider(
        {'youtube_pot_provider': 'bgutil-rs', 'youtube_pot_server_url': 'http://127.0.0.1:4418'},
        tools_dir=tools_dir,
    )
    assert info_timeout.available is False
    procs[2].terminate.assert_called_once()


def test_pot_provider_bgutil_deno_ignores_non_deno_custom_path_and_aborts_on_install_failure(
    tmp_path, monkeypatch, caplog
):
    tools_dir = tmp_path / 'youtube_tools'
    fake_node = tmp_path / 'node'
    fake_node.write_bytes(b'node-bin')
    monkeypatch.setattr(yt, '_find_system_binary', lambda name: '/usr/local/bin/deno' if name == 'deno' else None)
    monkeypatch.setattr(yt, '_probe_binary_version', lambda path, args=None: 'deno 2.9.8')
    monkeypatch.setattr(yt, '_ping_pot_server', lambda url, timeout=2.0: (False, ''))
    monkeypatch.setattr(yt, '_wait_for_pot_server', lambda url, proc, timeout=20.0: (True, '1.2.2'))

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {'tag_name': '1.2.2'}
            return resp

    monkeypatch.setattr(yt, '_build_requests_session', lambda proxy=None: FakeSession())

    repo_zip = _make_zip_bytes({
        'bgutil-ytdlp-pot-provider-1.2.2/server/src/main.ts': b'console.log("ok");\n',
        'bgutil-ytdlp-pot-provider-1.2.2/server/deno.json': b'{}\n',
    })

    def _fake_download(url, dest, proxy=None, expected_sha256=None, timeout=120):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(repo_zip)
        return dest

    monkeypatch.setattr(yt, '_download_file', _fake_download)

    # First: deno install failure must NOT commit broken bgutil-deno dir
    fail_res = MagicMock()
    fail_res.returncode = 1
    fail_res.stdout = 'network failed'
    monkeypatch.setattr(yt.subprocess, 'run', lambda cmd, **kwargs: fail_res)

    failed_info = yt.ensure_pot_provider(
        {
            'youtube_ejs_runtime': 'node',
            'youtube_js_runtime_path': str(fake_node),
            'youtube_pot_provider': 'bgutil-deno',
            'youtube_pot_server_url': 'http://127.0.0.1:4417',
        },
        tools_dir=tools_dir,
    )
    assert failed_info.available is False
    assert not (tools_dir / 'bgutil-deno').exists()

    # Second: deno install succeeds; must invoke real deno (NOT fake_node!) with --allow-scripts=npm:canvas
    install_calls = []

    def _ok_run(cmd, **kwargs):
        install_calls.append(cmd)
        res = MagicMock()
        res.returncode = 0
        res.stdout = 'ok'
        return res

    monkeypatch.setattr(yt.subprocess, 'run', _ok_run)
    fake_proc = MagicMock()
    fake_proc.pid = 54321
    fake_proc.poll.return_value = None
    spawned_cmds = []
    monkeypatch.setattr(yt.subprocess, 'Popen', lambda cmd, **kwargs: (spawned_cmds.append(cmd), fake_proc)[1])

    with caplog.at_level(logging.INFO, logger='biliup'):
        opts = yt.build_youtube_ydl_opts(
            {'format': 'best'},
            cfg={
                'youtube_ejs_runtime': 'node',
                'youtube_js_runtime_path': str(fake_node),
                'youtube_pot_provider': 'bgutil-deno',
                'youtube_pot_server_url': 'http://127.0.0.1:4417',
            },
            for_download=True,
            tools_dir=tools_dir,
        )

    assert opts['extractor_args'] == {'youtubepot-bgutilhttp': {'base_url': ['http://127.0.0.1:4417']}}
    assert install_calls[0][:3] == ['/usr/local/bin/deno', 'install', '--allow-scripts=npm:canvas']
    assert spawned_cmds[0][:4] == ['/usr/local/bin/deno', 'run', '-A', 'src/main.ts']
    assert 'Brainicism/bgutil-ytdlp-pot-provider' in caplog.text


def test_pot_provider_external_connects_cleanly(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    monkeypatch.setattr(yt, '_find_system_binary', lambda name: '/usr/local/bin/deno' if name == 'deno' else None)
    monkeypatch.setattr(yt, '_probe_binary_version', lambda path, args=None: 'deno 2.9.8')
    monkeypatch.setattr(yt, '_ping_pot_server', lambda url, timeout=2.0: (True, '1.2.2'))

    opts = yt.build_youtube_ydl_opts(
        {},
        cfg={
            'youtube_ejs_runtime': 'auto',
            'youtube_pot_provider': 'external',
            'youtube_pot_server_url': 'http://192.168.1.50:4416',
        },
        for_download=True,
        tools_dir=tools_dir,
    )
    assert opts['extractor_args'] == {'youtubepot-bgutilhttp': {'base_url': ['http://192.168.1.50:4416']}}


def test_ping_pot_server_disables_trust_env_on_loopback(monkeypatch):
    seen = {}

    class FakeSession:
        def __init__(self):
            self.trust_env = True

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, timeout=2.0):
            seen['url'] = url
            seen['trust_env'] = self.trust_env
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {'version': '1.2.2'}
            return resp

    monkeypatch.setenv('ALL_PROXY', 'socks5h://127.0.0.1:10808')
    monkeypatch.setattr(yt.requests, 'Session', FakeSession)

    ok, ver = yt._ping_pot_server('http://127.0.0.1:4416')
    assert ok is True
    assert ver == '1.2.2'
    assert seen['trust_env'] is False


def test_bgutil_rs_root_zip_extraction_no_same_file_error_and_hung_respawn(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    exe_name = 'bgutil-pot.exe' if os.name == 'nt' else 'bgutil-pot'
    zip_bytes = _make_zip_bytes({exe_name: b'root-level-bgutil-binary'})

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            asset_name = 'bgutil-pot-windows-x86_64.zip' if os.name == 'nt' else 'bgutil-pot-linux-x86_64.zip'
            resp.json.return_value = {
                'tag_name': 'v0.2.0',
                'assets': [{'name': asset_name, 'browser_download_url': f'https://github.com/x/{asset_name}'}],
            }
            return resp

    monkeypatch.setattr(yt, '_build_requests_session', lambda proxy=None: FakeSession())

    def _fake_download(url, dest, proxy=None, expected_sha256=None, timeout=120):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(zip_bytes)
        return dest

    monkeypatch.setattr(yt, '_download_file', _fake_download)

    bin_path, downloaded = yt._ensure_bgutil_rs_binary({}, tools_dir=tools_dir)
    assert downloaded is True
    assert bin_path.is_file()

    # Simulate hung managed process on same port -> must be terminated before respawn
    procs = []

    def _fake_popen(cmd, **kwargs):
        p = MagicMock()
        p.pid = 60000 + len(procs)
        p.poll.return_value = None
        procs.append(p)
        return p

    monkeypatch.setattr(yt.subprocess, 'Popen', _fake_popen)
    monkeypatch.setattr(yt, '_ping_pot_server', lambda url, timeout=2.0: (False, ''))
    monkeypatch.setattr(yt, '_wait_for_pot_server', lambda url, proc, timeout=20.0: (True, '0.2.0'))

    info1 = yt.ensure_pot_provider(
        {'youtube_pot_provider': 'bgutil-rs', 'youtube_pot_server_url': 'http://127.0.0.1:4416'},
        tools_dir=tools_dir,
    )
    assert info1.available is True
    assert len(procs) == 1

    # Second call sees ping=False (hung process) -> terminates procs[0] and spawns procs[1]
    info2 = yt.ensure_pot_provider(
        {'youtube_pot_provider': 'bgutil-rs', 'youtube_pot_server_url': 'http://127.0.0.1:4416'},
        tools_dir=tools_dir,
    )
    assert info2.available is True
    assert len(procs) == 2
    procs[0].terminate.assert_called_once()


def test_web_youtube_endpoints_validation_and_cleared_proxy(monkeypatch):
    from aiohttp import web as aiohttp_web
    from aiohttp.test_utils import make_mocked_request
    import biliup.web as biliup_web
    from biliup.config import config

    async def _run():
        orig_proxy = config.data.get('youtube_tool_proxy')
        config.data['youtube_tool_proxy'] = 'http://127.0.0.1:9999'
        try:
            monkeypatch.setattr(
                yt,
                'get_youtube_tools_status',
                lambda cfg=None: {'current_version': '2026.12.06', 'source': 'builtin', 'current_ejs_version': '0.9.0'},
            )
            req_status = make_mocked_request('GET', '/v1/youtube/tools/status')
            resp_status = await biliup_web.youtube_tools_status(req_status)
            assert isinstance(resp_status, aiohttp_web.Response)
            assert resp_status.status == 200
            assert json.loads(resp_status.text)['current_version'] == '2026.12.06'

            seen_proxy = {}

            def _fake_check(cfg):
                seen_proxy['check'] = cfg.get('youtube_tool_proxy')
                return {'has_update': True, 'current_version': '2026.12.06', 'latest_version': '2026.12.25'}

            def _fake_update(cfg):
                seen_proxy['update'] = cfg.get('youtube_tool_proxy')
                return {'updated': True, 'current_version': '2026.12.25', 'message': 'ok'}

            monkeypatch.setattr(yt, 'check_yt_dlp_update', _fake_check)
            monkeypatch.setattr(yt, 'update_yt_dlp', _fake_update)

            # Invalid proxy scheme returns HTTP 400
            req_bad = make_mocked_request('GET', '/v1/youtube/yt-dlp/check-update?proxy=ftp://127.0.0.1:21')
            resp_bad = await biliup_web.youtube_check_yt_dlp_update(req_bad)
            assert resp_bad.status == 400

            # Explicit empty proxy overrides saved proxy!
            req_cleared = make_mocked_request('GET', '/v1/youtube/yt-dlp/check-update?proxy=')
            resp_cleared = await biliup_web.youtube_check_yt_dlp_update(req_cleared)
            assert resp_cleared.status == 200
            assert seen_proxy['check'] == ''

            # Valid proxy on POST update
            req_update = make_mocked_request('POST', '/v1/youtube/yt-dlp/update')

            async def _fake_json():
                return {'proxy': 'socks5h://127.0.0.1:10808'}

            req_update.json = _fake_json
            resp_update = await biliup_web.youtube_update_yt_dlp(req_update)
            assert resp_update.status == 200
            assert json.loads(resp_update.text)['updated'] is True
            assert seen_proxy['update'] == 'socks5h://127.0.0.1:10808'

            # Invalid proxy port returns HTTP 400
            req_bad_port = make_mocked_request('GET', '/v1/youtube/yt-dlp/check-update?proxy=http://127.0.0.1:99999')
            resp_bad_port = await biliup_web.youtube_check_yt_dlp_update(req_bad_port)
            assert resp_bad_port.status == 400

            # Exception paths return clean 500/502 JSON without NameError on logger
            monkeypatch.setattr(yt, 'get_youtube_tools_status', lambda cfg=None: (_ for _ in ()).throw(RuntimeError('boom')))
            resp_err_status = await biliup_web.youtube_tools_status(make_mocked_request('GET', '/v1/youtube/tools/status'))
            assert resp_err_status.status == 500
            assert 'error' in json.loads(resp_err_status.text)

            monkeypatch.setattr(yt, 'check_yt_dlp_update', lambda cfg=None: (_ for _ in ()).throw(RuntimeError('net err')))
            resp_err_check = await biliup_web.youtube_check_yt_dlp_update(make_mocked_request('GET', '/v1/youtube/yt-dlp/check-update'))
            assert resp_err_check.status == 502
            assert 'error' in json.loads(resp_err_check.text)

            monkeypatch.setattr(yt, 'update_yt_dlp', lambda cfg=None: (_ for _ in ()).throw(RuntimeError('dl err')))
            req_err_upd = make_mocked_request('POST', '/v1/youtube/yt-dlp/update')
            req_err_upd.json = lambda: asyncio.sleep(0, result={})
            resp_err_upd = await biliup_web.youtube_update_yt_dlp(req_err_upd)
            assert resp_err_upd.status == 502
            assert 'error' in json.loads(resp_err_upd.text)

            # Verify create_app().on_cleanup invokes _cleanup_managed_processes cleanly (no NameError on sys)
            cleanup_called = []
            monkeypatch.setattr(yt, '_cleanup_managed_processes', lambda: cleanup_called.append(True))
            app = biliup_web.create_app()
            for cb in app.on_cleanup:
                await cb(app)
            assert cleanup_called == [True]
        finally:
            if orig_proxy is None:
                config.data.pop('youtube_tool_proxy', None)
            else:
                config.data['youtube_tool_proxy'] = orig_proxy

    asyncio.run(_run())
