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

_REAL_CLEANUP_MANAGED_PROCESSES = yt._cleanup_managed_processes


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
    monkeypatch.setattr(yt, '_pending_override_swap', None)
    monkeypatch.setattr(yt, '_pending_obsolete_cleanup', None)
    monkeypatch.setattr(yt, '_last_deferred_update_error', None)
    monkeypatch.setattr(yt, '_deno_download_backoff', None)
    yt._binary_version_cache.clear()
    orig_sys_path = list(sys.path)
    orig_meta_path = list(sys.meta_path)
    orig_yt_modules = {
        k: v for k, v in sys.modules.items()
        if k == 'yt_dlp' or k.startswith('yt_dlp.')
        or k == 'yt_dlp_ejs' or k.startswith('yt_dlp_ejs.')
        or k == 'yt_dlp_plugins' or k.startswith('yt_dlp_plugins.')
    }
    orig_active = yt._active_override_path
    orig_finder = yt._active_override_finder
    yield
    _REAL_CLEANUP_MANAGED_PROCESSES()
    yt._set_override_sys_path(None)
    sys.path[:] = orig_sys_path
    sys.meta_path[:] = orig_meta_path
    for mod_name in list(sys.modules.keys()):
        if (
            mod_name == 'yt_dlp' or mod_name.startswith('yt_dlp.')
            or mod_name == 'yt_dlp_ejs' or mod_name.startswith('yt_dlp_ejs.')
            or mod_name == 'yt_dlp_plugins' or mod_name.startswith('yt_dlp_plugins.')
        ):
            sys.modules.pop(mod_name, None)
    sys.modules.update(orig_yt_modules)
    yt._active_override_path = orig_active
    yt._active_override_finder = orig_finder
    yt._binary_version_cache.clear()


def test_safe_extract_zip_blocks_traversal_and_symlinks(tmp_path):
    out_dir = tmp_path / 'out'
    bad_zip = tmp_path / 'bad.zip'
    bad_zip.write_bytes(_make_zip_bytes({'../escape.txt': b'nope'}))
    with pytest.raises(ValueError, match='不安全'):
        yt._safe_extract_zip(bad_zip, out_dir)
    assert not (tmp_path / 'escape.txt').exists()

    sym_zip = tmp_path / 'sym.zip'
    with zipfile.ZipFile(sym_zip, 'w') as zf:
        info = zipfile.ZipInfo('link')
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, '/etc/passwd')
    with pytest.raises(ValueError, match='符号链接'):
        yt._safe_extract_zip(sym_zip, tmp_path / 'out2')
    assert not (tmp_path / 'out2' / 'link').exists()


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
    assert not (tmp_path / 'evil.txt').exists()


def test_atomic_replace_preserves_backup_when_restore_fails(tmp_path, monkeypatch):
    target = tmp_path / 'target'
    target.mkdir()
    (target / 'old.txt').write_text('old', encoding='utf-8')
    staging = tmp_path / 'staging'
    staging.mkdir()

    real_move = yt.shutil.move
    calls = {'n': 0}

    def _failing_move(src, dst):
        calls['n'] += 1
        if calls['n'] == 1:
            return real_move(src, dst)
        raise OSError('disk full')

    monkeypatch.setattr(yt.shutil, 'move', _failing_move)
    with pytest.raises(OSError, match='disk full'):
        yt._atomic_replace_dir(staging, target)
    assert not target.exists()
    backups = list(tmp_path.glob('.target.bak-*'))
    assert len(backups) == 1
    assert (backups[0] / 'old.txt').read_text(encoding='utf-8') == 'old'


def test_yt_dlp_override_installs_meta_path_finder_loads_module_and_cleans_obsolete(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    override_dir = tools_dir / 'yt-dlp'
    (override_dir / 'yt_dlp').mkdir(parents=True)
    (override_dir / 'yt_dlp' / '__init__.py').write_text('__override_marker__ = "2026.12.20"\n', encoding='utf-8')
    yt._write_manifest(
        override_dir / 'manifest.json',
        {'yt_dlp_version': '2026.12.20', 'yt_dlp_ejs_version': '0.9.1'},
    )

    # Override newer than builtin -> MetaPathFinder installed at sys.meta_path[0] and actually imports override yt_dlp
    monkeypatch.setattr(yt, 'get_builtin_yt_dlp_version', lambda tools_dir=None: '2026.12.06')
    monkeypatch.setattr(yt, 'get_builtin_ejs_version', lambda tools_dir=None: '0.9.0')
    state = yt.activate_yt_dlp_override(tools_dir)
    assert state['source'] == 'override'
    assert state['current_version'] == '2026.12.20'
    assert str(override_dir.resolve()) == sys.path[0]
    assert isinstance(sys.meta_path[0], yt._YtDlpOverrideFinder)
    assert sys.meta_path[0].override_dir == str(override_dir.resolve())

    loaded_mod = yt.get_yt_dlp(tools_dir)
    assert getattr(loaded_mod, '__override_marker__', None) == '2026.12.20'
    assert str(override_dir.resolve()) in str(Path(loaded_mod.__file__).resolve())

    # New biliup release ships builtin >= override while idle -> removes finder & cleans obsolete override dir immediately
    monkeypatch.setattr(yt, 'get_builtin_yt_dlp_version', lambda tools_dir=None: '2026.12.20')
    monkeypatch.setattr(yt, 'get_builtin_ejs_version', lambda tools_dir=None: '0.9.1')
    state_idle = yt.activate_yt_dlp_override(tools_dir)
    assert state_idle['source'] == 'builtin'
    assert yt._pending_obsolete_cleanup is None
    assert not override_dir.exists()
    assert str(override_dir.resolve()) not in sys.path
    assert not any(isinstance(f, yt._YtDlpOverrideFinder) for f in sys.meta_path)


def test_yt_dlp_override_defers_obsolete_cleanup_while_job_active(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    override_dir = tools_dir / 'yt-dlp'
    (override_dir / 'yt_dlp').mkdir(parents=True)
    (override_dir / 'yt_dlp' / '__init__.py').write_text('__override_marker__ = "2026.12.20"\n', encoding='utf-8')
    yt._write_manifest(
        override_dir / 'manifest.json',
        {'yt_dlp_version': '2026.12.20', 'yt_dlp_ejs_version': '0.9.1'},
    )

    monkeypatch.setattr(yt, 'get_builtin_yt_dlp_version', lambda tools_dir=None: '2026.12.06')
    monkeypatch.setattr(yt, 'get_builtin_ejs_version', lambda tools_dir=None: '0.9.0')
    state = yt.activate_yt_dlp_override(tools_dir)
    assert state['source'] == 'override'

    # New biliup release ships builtin >= override while a job is active -> defers cleanup without UnboundLocalError
    monkeypatch.setattr(yt, 'get_builtin_yt_dlp_version', lambda tools_dir=None: '2026.12.20')
    monkeypatch.setattr(yt, 'get_builtin_ejs_version', lambda tools_dir=None: '0.9.1')
    with yt.track_yt_dlp_job():
        state_active = yt.activate_yt_dlp_override(tools_dir)
        assert state_active['source'] == 'builtin'
        assert yt._pending_obsolete_cleanup == override_dir
        assert override_dir.exists()
    # Exiting active job flushes obsolete cleanup automatically
    assert not override_dir.exists()
    assert str(override_dir.resolve()) not in sys.path
    assert not any(isinstance(f, yt._YtDlpOverrideFinder) for f in sys.meta_path)


def test_check_update_deferred_swap_repeat_skip_and_plugin_finder_cleanup(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    override_dir = tools_dir / 'yt-dlp'
    (override_dir / 'yt_dlp').mkdir(parents=True)
    (override_dir / 'yt_dlp' / '__init__.py').write_text('__version__ = "2026.12.10"\n', encoding='utf-8')
    yt._write_manifest(override_dir / 'manifest.json', {'yt_dlp_version': '2026.12.10', 'yt_dlp_ejs_version': '0.9.0'})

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
    wheel_downloads = {'count': 0}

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
                wheel_downloads['count'] += 1
                return FakeResp(content=yt_whl)
            if url.endswith('yt_dlp_ejs.whl'):
                wheel_downloads['count'] += 1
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

    # While a job is active, even if an earlier obsolete cleanup was queued, a new deferred swap clears it!
    with yt.track_yt_dlp_job():
        yt._pending_obsolete_cleanup = override_dir
        res = yt.update_yt_dlp({}, tools_dir=tools_dir)
        assert res['updated'] is True
        assert res['reloaded'] is False
        assert yt._pending_override_swap is not None
        assert yt._pending_obsolete_cleanup is None
        assert '2026.12.10' in (override_dir / 'yt_dlp' / '__init__.py').read_text(encoding='utf-8')
        assert stale_finder in sys.meta_path

    # Exiting the last active job atomically swaps override_dir and cleans PluginFinder!
    assert yt._pending_override_swap is None
    assert yt._pending_yt_dlp_reload is False
    assert stale_finder not in sys.meta_path
    assert '2026.12.25' in (override_dir / 'yt_dlp' / '__init__.py').read_text(encoding='utf-8')
    assert (override_dir / 'yt_dlp_ejs' / '__init__.py').is_file()

    # Retrying update when override already matches latest skips redownloading!
    dl_before = wheel_downloads['count']
    res_repeat = yt.update_yt_dlp({}, tools_dir=tools_dir)
    assert res_repeat['updated'] is False
    assert wheel_downloads['count'] == dl_before


def test_validation_guards_proxy_mirror_arch_and_custom_runtime_path(tmp_path, monkeypatch, caplog):
    with pytest.raises(ValueError, match='代理地址格式无效') as exc_scheme:
        yt.validate_proxy_url('ftp://secretuser:secretpass@127.0.0.1:21')
    assert 'secretpass' not in str(exc_scheme.value)
    with pytest.raises(ValueError, match='代理地址格式无效'):
        yt.validate_proxy_url('file:///etc/passwd')
    with pytest.raises(ValueError, match='端口号无效') as exc_port:
        yt.validate_proxy_url('http://secretuser:secretpass@127.0.0.1:99999')
    assert 'secretpass' not in str(exc_port.value)
    with pytest.raises(ValueError, match='端口号无效'):
        yt.validate_proxy_url('http://127.0.0.1:0')
    assert yt.validate_proxy_url('socks5h://127.0.0.1:10808') == 'socks5h://127.0.0.1:10808'

    # Explicit proxy disables trust_env so it takes precedence over HTTPS_PROXY
    with yt._build_requests_session('http://127.0.0.1:7890') as explicit_sess:
        assert explicit_sess.trust_env is False
        assert explicit_sess.proxies['https'] == 'http://127.0.0.1:7890'
    with yt._build_requests_session(None) as env_sess:
        assert env_sess.trust_env is True

    # Mirror MUST be HTTPS (reject plain HTTP and other schemes)
    with pytest.raises(ValueError, match='https://'):
        yt._normalize_mirror_url('https://github.com/a/b', 'http://mirror.example.com')
    with pytest.raises(ValueError, match='https://'):
        yt._normalize_mirror_url('https://github.com/a/b', 'javascript://evil')

    # Malformed / out-of-range PO Token ports must degrade cleanly without raising
    for bad_url in ('http://127.0.0.1:99999', '0.0.0.0:abc', 'http://127.0.0.1:0'):
        bad_pot = yt.ensure_pot_provider(
            {'youtube_pot_provider': 'external', 'youtube_pot_server_url': bad_url},
            tools_dir=tmp_path / 'youtube_tools',
        )
        assert bad_pot.available is False
        assert '端口号无效' in bad_pot.error

    # Managed provider rejects non-loopback bind addresses (e.g. 0.0.0.0)
    non_loop = yt.ensure_pot_provider(
        {'youtube_pot_provider': 'bgutil-rs', 'youtube_pot_server_url': 'http://0.0.0.0:4416'},
        tools_dir=tmp_path / 'youtube_tools',
    )
    assert non_loop.available is False
    assert '仅允许绑定本机回环地址' in non_loop.error

    # Unsupported CPU architecture rejected explicitly
    monkeypatch.setattr(yt.platform, 'machine', lambda: 'riscv64')
    with pytest.raises(RuntimeError, match='暂不支持自动下载当前 CPU 架构'):
        yt._get_deno_release_asset()

    # Windows-style separators stripped on all platforms
    assert yt._sanitize_filename(r'..\..\bgutil-pot.exe') == 'bgutil-pot.exe'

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
        {
            'name': 'bgutil-pot-linux-x86_64',
            'browser_download_url': 'https://github.com/x/bin',
            'digest': 'sha256:' + 'a' * 64,
        },
    ]
    name, url, sha256 = yt._match_bgutil_rs_asset_name(assets)
    assert name == 'bgutil-pot-linux-x86_64'
    assert url == 'https://github.com/x/bin'
    assert sha256 == 'a' * 64


def test_js_runtime_reuses_supported_host_node_and_skips_old_node(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    monkeypatch.setattr(yt, '_find_system_binary', lambda name: '/usr/bin/node' if name == 'node' else None)
    monkeypatch.setattr(yt, '_probe_binary_version', lambda path, args=None: 'v22.12.0')
    download_called = False

    def _fail_dl(*args, **kwargs):
        nonlocal download_called
        download_called = True
        raise AssertionError('should not download deno when supported host node exists')

    monkeypatch.setattr(yt, '_download_file', _fail_dl)

    info = yt.ensure_js_runtime({'youtube_ejs_runtime': 'auto'}, tools_dir=tools_dir)
    assert info is not None
    assert info.name == 'node'
    assert info.path == '/usr/bin/node'
    assert info.source == 'system'
    assert info.downloaded is False
    assert download_called is False

    # Old Node v20.19.0 or unprobeable empty version is skipped in node mode
    monkeypatch.setattr(yt, '_probe_binary_version', lambda path, args=None: 'v20.19.0')
    assert yt.ensure_js_runtime({'youtube_ejs_runtime': 'node'}, tools_dir=tools_dir) is None
    monkeypatch.setattr(yt, '_probe_binary_version', lambda path, args=None: '')
    assert yt.ensure_js_runtime({'youtube_ejs_runtime': 'node'}, tools_dir=tools_dir) is None

    # Relative custom path is resolved to absolute path before returning
    rel_dir = tmp_path / 'rel_bin'
    rel_dir.mkdir()
    rel_deno = rel_dir / 'deno'
    rel_deno.write_bytes(b'fake')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(yt, '_probe_binary_version', lambda path, args=None: 'deno 2.9.8')
    rel_info = yt.ensure_js_runtime({'youtube_js_runtime_path': 'rel_bin/deno'}, tools_dir=tools_dir)
    assert rel_info is not None
    assert Path(rel_info.path).is_absolute()
    assert rel_info.path == str(rel_deno.resolve())


def test_js_runtime_downloads_deno_with_sha256_and_backoff_on_failure(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    monkeypatch.setattr(yt.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(yt.platform, 'machine', lambda: 'x86_64')
    monkeypatch.setattr(yt, '_find_system_binary', lambda name: None)
    monkeypatch.setattr(yt, '_probe_binary_version', lambda path, args=None: 'deno 2.9.8')
    exe_name = 'deno'
    deno_zip = _make_zip_bytes({exe_name: b'fake-deno-binary'})
    deno_sha = hashlib.sha256(deno_zip).hexdigest()

    # Failure enters backoff so subsequent check does NOT retry immediately
    checksum_calls = {'n': 0}

    def _fail_checksum(*args, **kwargs):
        checksum_calls['n'] += 1
        return None

    monkeypatch.setattr(yt, '_fetch_sha256_checksum', _fail_checksum)
    with pytest.raises(RuntimeError, match='SHA256'):
        yt.ensure_js_runtime({'youtube_ejs_runtime': 'auto'}, tools_dir=tools_dir)
    with pytest.raises(RuntimeError, match='冷却退避'):
        yt.ensure_js_runtime({'youtube_ejs_runtime': 'auto'}, tools_dir=tools_dir)
    assert checksum_calls['n'] == 1

    # Changing mirror/proxy clears backoff and succeeds with SHA256 verification
    seen_urls = []
    monkeypatch.setattr(yt, '_fetch_sha256_checksum', lambda *a, **kw: deno_sha)

    def _fake_download(url, dest, proxy=None, expected_sha256=None, timeout=120):
        assert expected_sha256 == deno_sha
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
    assert '未在系统环境中检测到' in caplog.text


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


def test_pot_provider_bgutil_rs_lifecycle_port_change_invalid_config_and_timeout_cleanup(
    tmp_path, monkeypatch, caplog
):
    tools_dir = tmp_path / 'youtube_tools'
    monkeypatch.setattr(yt.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(yt.platform, 'machine', lambda: 'x86_64')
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
    monkeypatch.setattr(yt, '_fetch_sha256_checksum', lambda *a, **kw: None)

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
                'youtube_pot_server_url': '127.0.0.1:4416',
            },
            for_download=True,
            tools_dir=tools_dir,
        )

    assert opts['extractor_args'] == {'youtubepot-bgutilhttp': {'base_url': ['http://127.0.0.1:4416']}}
    assert spawned_cmds[0][-4:] == ['--host', '127.0.0.1', '--port', '4416']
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

    # Invalid URL or unsupported provider MUST also terminate running managed process
    info_bad = yt.ensure_pot_provider(
        {'youtube_pot_provider': 'bgutil-rs', 'youtube_pot_server_url': 'http://127.0.0.1:99999'},
        tools_dir=tools_dir,
    )
    assert info_bad.available is False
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


def test_pot_provider_bgutil_deno_no_master_fallback_sets_deno_dir_and_port(
    tmp_path, monkeypatch, caplog
):
    tools_dir = tmp_path / 'youtube_tools'
    fake_node = tmp_path / 'node'
    fake_node.write_bytes(b'node-bin')
    monkeypatch.setattr(yt, '_find_system_binary', lambda name: '/usr/local/bin/deno' if name == 'deno' else None)
    monkeypatch.setattr(yt, '_probe_binary_version', lambda path, args=None: 'deno 2.9.8')
    monkeypatch.setattr(yt, '_ping_pot_server', lambda url, timeout=2.0: (False, ''))
    monkeypatch.setattr(yt, '_wait_for_pot_server', lambda url, proc, timeout=20.0: (True, '1.2.2'))

    # Missing release tag must NOT fall back to unpinned master zip
    class EmptyTagSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            resp.json.return_value = {'tag_name': ''}
            return resp

    monkeypatch.setattr(yt, '_build_requests_session', lambda proxy=None: EmptyTagSession())
    no_tag_info = yt.ensure_pot_provider(
        {'youtube_pot_provider': 'bgutil-deno', 'youtube_pot_server_url': 'http://127.0.0.1:4417'},
        tools_dir=tools_dir,
    )
    assert no_tag_info.available is False
    assert 'master' in no_tag_info.error

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            resp.raise_for_status.return_value = None
            resp.json.return_value = {'tag_name': '2.0.2'}
            return resp

    monkeypatch.setattr(yt, '_build_requests_session', lambda proxy=None: FakeSession())

    repo_zip = _make_zip_bytes({
        'bgutil-ytdlp-pot-provider-2.0.2/server/src/main.ts': b'program.option("-H, --host <HOST>");\n',
        'bgutil-ytdlp-pot-provider-2.0.2/server/deno.json': b'{}\n',
    })
    downloaded_urls = []

    def _fake_download(url, dest, proxy=None, expected_sha256=None, timeout=120):
        downloaded_urls.append(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(repo_zip)
        return dest

    monkeypatch.setattr(yt, '_download_file', _fake_download)

    # deno install failure must NOT commit broken bgutil-deno dir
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
            'youtube_github_mirror': 'https://gh-proxy.com',
        },
        tools_dir=tools_dir,
    )
    assert failed_info.available is False
    assert not (tools_dir / 'bgutil-deno').exists()
    # Must bypass unverified mirror for bgutil-deno tag source zip (no upstream SHA256)
    assert downloaded_urls[-1] == 'https://github.com/Brainicism/bgutil-ytdlp-pot-provider/archive/refs/tags/2.0.2.zip'

    # Pre-2.0 cached server lacking --host option declaration (even if mentioned in comments) must be replaced
    stale_entry = tools_dir / 'bgutil-deno' / 'server' / 'src' / 'main.ts'
    stale_entry.parent.mkdir(parents=True, exist_ok=True)
    stale_entry.write_text('// TODO: add --host flag\nconsole.log("legacy 1.2.2");\n', encoding='utf-8')

    # deno install succeeds; must use real deno, set DENO_DIR under tools_dir, and pass --host 127.0.0.1 --port 4417
    install_calls = []
    install_envs = []

    def _ok_run(cmd, **kwargs):
        install_calls.append(cmd)
        install_envs.append(kwargs.get('env') or {})
        res = MagicMock()
        res.returncode = 0
        res.stdout = 'ok'
        return res

    monkeypatch.setattr(yt.subprocess, 'run', _ok_run)
    fake_proc = MagicMock()
    fake_proc.pid = 54321
    fake_proc.poll.return_value = None
    spawned_cmds = []
    spawned_envs = []

    def _capture_popen(cmd, **kwargs):
        spawned_cmds.append(cmd)
        spawned_envs.append(kwargs.get('env') or {})
        return fake_proc

    monkeypatch.setattr(yt.subprocess, 'Popen', _capture_popen)

    with caplog.at_level(logging.INFO, logger='biliup'):
        opts = yt.build_youtube_ydl_opts(
            {'format': 'best'},
            cfg={
                'youtube_ejs_runtime': 'node',
                'youtube_js_runtime_path': str(fake_node),
                'youtube_pot_provider': 'bgutil-deno',
                'youtube_pot_server_url': 'http://127.0.0.1:4417',
                'youtube_github_mirror': 'https://gh-proxy.com',
            },
            for_download=True,
            tools_dir=tools_dir,
        )

    assert opts['extractor_args'] == {'youtubepot-bgutilhttp': {'base_url': ['http://127.0.0.1:4417']}}
    assert install_calls[0][:3] == ['/usr/local/bin/deno', 'install', '--allow-scripts=npm:canvas']
    assert str(tools_dir.resolve()) in install_envs[0].get('DENO_DIR', '')
    assert spawned_cmds[0] == ['/usr/local/bin/deno', 'run', '-A', 'src/main.ts', '--host', '127.0.0.1', '--port', '4417']
    assert str((tools_dir / 'bgutil-deno' / 'deno_cache').resolve()) == spawned_envs[0].get('DENO_DIR')
    assert 'Brainicism/bgutil-ytdlp-pot-provider' in caplog.text
    assert '--host' in stale_entry.read_text(encoding='utf-8')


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

    # When external PO Token health check fails, explicitly disable fetch_pot so bgutil doesn't default to 127.0.0.1:4416
    monkeypatch.setattr(yt, '_ping_pot_server', lambda url, timeout=2.0: (False, ''))
    opts_down = yt.build_youtube_ydl_opts(
        {},
        cfg={
            'youtube_ejs_runtime': 'auto',
            'youtube_pot_provider': 'external',
            'youtube_pot_server_url': 'http://192.168.1.50:4417',
        },
        for_download=False,
        tools_dir=tools_dir,
    )
    assert opts_down['extractor_args'] == {'youtube': {'fetch_pot': ['never']}}


def test_ping_pot_server_disables_trust_env_for_both_loopback_and_external(monkeypatch):
    seen = []

    class FakeSession:
        def __init__(self):
            self.trust_env = True

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, timeout=2.0):
            seen.append((url, self.trust_env))
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {'version': '1.2.2'}
            return resp

    monkeypatch.setenv('ALL_PROXY', 'socks5h://127.0.0.1:10808')
    monkeypatch.setattr(yt.requests, 'Session', FakeSession)

    ok1, ver1 = yt._ping_pot_server('http://127.0.0.1:4416')
    ok2, ver2 = yt._ping_pot_server('http://192.168.1.50:4416')
    assert (ok1, ver1) == (True, '1.2.2')
    assert (ok2, ver2) == (True, '1.2.2')
    assert seen == [
        ('http://127.0.0.1:4416/ping', False),
        ('http://192.168.1.50:4416/ping', False),
    ]


def test_bgutil_rs_root_zip_extraction_no_same_file_error_and_hung_respawn(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    monkeypatch.setattr(yt.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(yt.platform, 'machine', lambda: 'x86_64')
    zip_bytes = _make_zip_bytes({'bgutil-pot': b'root-level-bgutil-binary'})
    zip_sha = hashlib.sha256(zip_bytes).hexdigest()

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            asset_name = 'bgutil-pot-linux-x86_64.zip'
            resp.json.return_value = {
                'tag_name': 'v0.2.0',
                'assets': [
                    {
                        'name': asset_name,
                        'browser_download_url': f'https://github.com/x/{asset_name}',
                        'digest': f'sha256:{zip_sha}',
                    }
                ],
            }
            return resp

    monkeypatch.setattr(yt, '_build_requests_session', lambda proxy=None: FakeSession())

    def _fake_download(url, dest, proxy=None, expected_sha256=None, timeout=120):
        assert expected_sha256 == zip_sha
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(zip_bytes)
        return dest

    monkeypatch.setattr(yt, '_download_file', _fake_download)

    bin_path, downloaded = yt._ensure_bgutil_rs_binary({}, tools_dir=tools_dir)
    assert downloaded is True
    assert bin_path.is_file()
    assert bin_path.read_bytes() == b'root-level-bgutil-binary'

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


def test_managed_pot_provider_normalizes_implicit_port_for_checks_and_client(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    rs_bin = tools_dir / 'bgutil-rs' / 'bgutil-pot'
    rs_bin.parent.mkdir(parents=True)
    rs_bin.write_text('bin', encoding='utf-8')

    monkeypatch.setattr(yt, '_ensure_bgutil_rs_binary', lambda cfg, td=None: (rs_bin, False))

    ping_urls = []
    wait_urls = []
    spawned_cmds = []

    def _fake_popen(cmd, **kwargs):
        spawned_cmds.append(cmd)
        p = MagicMock()
        p.pid = 61000 + len(spawned_cmds)
        p.poll.return_value = None
        return p

    monkeypatch.setattr(yt.subprocess, 'Popen', _fake_popen)
    monkeypatch.setattr(yt, '_ping_pot_server', lambda url, timeout=2.0: (ping_urls.append(url) or False, ''))
    monkeypatch.setattr(yt, '_wait_for_pot_server', lambda url, proc, timeout=20.0: (wait_urls.append(url) or True, '0.2.0'))

    # Managed IPv4 URL without explicit port -> normalized to :4416 everywhere
    info_v4 = yt.ensure_pot_provider(
        {'youtube_pot_provider': 'bgutil-rs', 'youtube_pot_server_url': 'http://127.0.0.1'},
        tools_dir=tools_dir,
    )
    assert info_v4.available is True
    assert info_v4.base_url == 'http://127.0.0.1:4416'
    assert ping_urls[-1] == 'http://127.0.0.1:4416'
    assert wait_urls[-1] == 'http://127.0.0.1:4416'
    assert spawned_cmds[-1][-4:] == ['--host', '127.0.0.1', '--port', '4416']

    # Managed IPv6 loopback URL without explicit port -> normalized to [::1]:4416
    info_v6 = yt.ensure_pot_provider(
        {'youtube_pot_provider': 'bgutil-rs', 'youtube_pot_server_url': 'http://[::1]'},
        tools_dir=tools_dir,
    )
    assert info_v6.available is True
    assert info_v6.base_url == 'http://[::1]:4416'
    assert ping_urls[-1] == 'http://[::1]:4416'
    assert wait_urls[-1] == 'http://[::1]:4416'
    assert spawned_cmds[-1][-4:] == ['--host', '::1', '--port', '4416']

    # External URL without port preserves its standard HTTPS/HTTP port instead of forcing :4416
    ext_ping_urls = []
    monkeypatch.setattr(yt, '_ping_pot_server', lambda url, timeout=2.0: (ext_ping_urls.append(url) or True, '1.0.0'))
    info_ext = yt.ensure_pot_provider(
        {'youtube_pot_provider': 'external', 'youtube_pot_server_url': 'https://pot.example.com'},
        tools_dir=tools_dir,
    )
    assert info_ext.available is True
    assert info_ext.base_url == 'https://pot.example.com'
    assert ext_ping_urls == ['https://pot.example.com']

    # Managed providers reject HTTPS URLs because local servers serve plaintext HTTP only
    for managed_provider in ('bgutil-rs', 'bgutil-deno'):
        info_https = yt.ensure_pot_provider(
            {'youtube_pot_provider': managed_provider, 'youtube_pot_server_url': 'https://127.0.0.1:4417'},
            tools_dir=tools_dir,
        )
        assert info_https.available is False
        assert 'http://' in info_https.error


def test_deferred_swap_failure_preserves_job_outcome_and_persisted_update_recovers_on_restart(
    tmp_path, monkeypatch
):
    tools_dir = tmp_path / 'youtube_tools'
    override_dir = tools_dir / 'yt-dlp'
    (override_dir / 'yt_dlp').mkdir(parents=True)
    (override_dir / 'yt_dlp' / '__init__.py').write_text('__version__ = "2026.12.10"\n', encoding='utf-8')
    yt._write_manifest(override_dir / 'manifest.json', {'yt_dlp_version': '2026.12.10', 'yt_dlp_ejs_version': '0.9.0'})

    monkeypatch.setattr(yt, 'get_builtin_yt_dlp_version', lambda tools_dir=None: '2026.12.06')
    monkeypatch.setattr(yt, 'get_builtin_ejs_version', lambda tools_dir=None: '0.9.0')

    # 1) Deferred install failure during track_yt_dlp_job() finally must NOT fail the completed job
    failing_staging = tools_dir / '.yt-dlp-staging-fail'
    (failing_staging / 'yt_dlp').mkdir(parents=True)
    (failing_staging / 'yt_dlp' / '__init__.py').write_text('__version__ = "2026.12.25"\n', encoding='utf-8')
    yt._write_manifest(failing_staging / 'manifest.json', {'yt_dlp_version': '2026.12.25', 'yt_dlp_ejs_version': '0.9.2'})
    yt._write_pending_update_marker(override_dir, failing_staging, '2026.12.25', '0.9.2')

    monkeypatch.setattr(yt, '_atomic_replace_dir', lambda src, dst: (_ for _ in ()).throw(OSError('locked')))
    job_result = None
    with yt.track_yt_dlp_job():
        yt._pending_override_swap = (failing_staging, override_dir)
        job_result = 'job-ok'
    assert job_result == 'job-ok'
    assert yt._last_deferred_update_error == 'locked'
    assert not failing_staging.exists()
    assert not yt._get_pending_update_marker_path(override_dir).exists()

    # Original job exception must also be preserved instead of replaced by deferred swap error
    failing_staging2 = tools_dir / '.yt-dlp-staging-fail2'
    (failing_staging2 / 'yt_dlp').mkdir(parents=True)
    with pytest.raises(RuntimeError, match='original-job-error'):
        with yt.track_yt_dlp_job():
            yt._pending_override_swap = (failing_staging2, override_dir)
            raise RuntimeError('original-job-error')

    # 2) Persisted staged update recovers automatically on startup (simulate restart clearing in-memory state)
    monkeypatch.undo()
    monkeypatch.setenv(yt.DEFAULT_TOOLS_DIR_ENV, str(tools_dir))
    monkeypatch.setattr(yt, 'get_builtin_yt_dlp_version', lambda tools_dir=None: '2026.12.06')
    monkeypatch.setattr(yt, 'get_builtin_ejs_version', lambda tools_dir=None: '0.9.0')

    persisted_staging = tools_dir / '.yt-dlp-staging-recover'
    (persisted_staging / 'yt_dlp').mkdir(parents=True)
    (persisted_staging / 'yt_dlp' / '__init__.py').write_text('__version__ = "2026.12.28"\n', encoding='utf-8')
    yt._write_manifest(persisted_staging / 'manifest.json', {'yt_dlp_version': '2026.12.28', 'yt_dlp_ejs_version': '0.9.3'})
    yt._write_pending_update_marker(override_dir, persisted_staging, '2026.12.28', '0.9.3')
    yt._pending_override_swap = None

    recovered = yt.activate_yt_dlp_override(tools_dir)
    assert recovered['source'] == 'override'
    assert recovered['current_version'] == '2026.12.28'
    assert not persisted_staging.exists()
    assert not yt._get_pending_update_marker_path(override_dir).exists()


def test_update_yt_dlp_rechecks_installed_version_under_lock_to_prevent_downgrade(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    override_dir = tools_dir / 'yt-dlp'
    (override_dir / 'yt_dlp').mkdir(parents=True)
    (override_dir / 'yt_dlp' / '__init__.py').write_text('__version__ = "2026.12.10"\n', encoding='utf-8')
    yt._write_manifest(override_dir / 'manifest.json', {'yt_dlp_version': '2026.12.10', 'yt_dlp_ejs_version': '0.9.0'})

    monkeypatch.setattr(yt, 'get_builtin_yt_dlp_version', lambda tools_dir=None: '2026.12.06')
    monkeypatch.setattr(yt, 'get_builtin_ejs_version', lambda tools_dir=None: '0.9.0')

    yt_whl = _make_zip_bytes({'yt_dlp/__init__.py': b'__version__ = "2026.12.20"\n'})
    ejs_whl = _make_zip_bytes({'yt_dlp_ejs/__init__.py': b'__version__ = "0.9.1"\n'})
    yt_meta = {
        'info': {'version': '2026.12.20', 'requires_dist': ["yt-dlp-ejs==0.9.1; extra == 'default'"]},
        'urls': [{
            'packagetype': 'bdist_wheel',
            'filename': 'yt_dlp-2026.12.20-py3-none-any.whl',
            'url': 'https://files.pythonhosted.org/yt_dlp.whl',
            'digests': {'sha256': hashlib.sha256(yt_whl).hexdigest()},
        }],
    }
    ejs_meta = {
        'info': {'version': '0.9.1'},
        'urls': [{
            'packagetype': 'bdist_wheel',
            'filename': 'yt_dlp_ejs-0.9.1-py3-none-any.whl',
            'url': 'https://files.pythonhosted.org/yt_dlp_ejs.whl',
            'digests': {'sha256': hashlib.sha256(ejs_whl).hexdigest()},
        }],
    }

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            resp.json.return_value = yt_meta if '/pypi/yt-dlp/' in url else ejs_meta
            return resp

    monkeypatch.setattr(yt, '_build_requests_session', lambda proxy=None: FakeSession())

    def _fake_download(url, dest, proxy=None, expected_sha256=None, timeout=120):
        # Simulate newer 2026.12.25 being promoted while this 2026.12.20 download is in flight
        yt._write_manifest(override_dir / 'manifest.json', {'yt_dlp_version': '2026.12.25', 'yt_dlp_ejs_version': '0.9.2'})
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(yt_whl if 'yt_dlp.whl' in url else ejs_whl)
        return dest

    monkeypatch.setattr(yt, '_download_file', _fake_download)

    res = yt.update_yt_dlp(cfg={}, tools_dir=tools_dir)
    assert res['updated'] is False
    assert res['current_version'] == '2026.12.25'
    assert yt.get_override_yt_dlp_info(tools_dir)['yt_dlp_version'] == '2026.12.25'


def test_pot_child_registered_before_readiness_wait_and_autoreload_respects_active_jobs(tmp_path, monkeypatch):
    import biliup.common.reload as reload_mod

    tools_dir = tmp_path / 'youtube_tools'
    rs_bin = tools_dir / 'bgutil-rs' / 'bgutil-pot'
    rs_bin.parent.mkdir(parents=True)
    rs_bin.write_text('bin', encoding='utf-8')
    monkeypatch.setattr(yt, '_ensure_bgutil_rs_binary', lambda cfg, td=None: (rs_bin, False))
    monkeypatch.setattr(yt, '_ping_pot_server', lambda url, timeout=2.0: (False, ''))

    spawned_proc = MagicMock()
    spawned_proc.pid = 62000
    spawned_proc.poll.return_value = None
    monkeypatch.setattr(yt.subprocess, 'Popen', lambda cmd, **kwargs: spawned_proc)

    seen_registered = []

    def _wait_and_trigger_cleanup(url, proc, timeout=20.0):
        # Record registration state rather than asserting inside callback (ensure_pot_provider catches Exception)
        seen_registered.append('bgutil-rs' in yt._managed_processes)
        yt._cleanup_managed_processes()
        spawned_proc.poll.return_value = 0
        return False, ''

    monkeypatch.setattr(yt, '_wait_for_pot_server', _wait_and_trigger_cleanup)
    info = yt.ensure_pot_provider(
        {'youtube_pot_provider': 'bgutil-rs', 'youtube_pot_server_url': 'http://127.0.0.1:4416'},
        tools_dir=tools_dir,
    )
    assert seen_registered == [True]
    assert info.available is False
    spawned_proc.terminate.assert_called_once()
    assert 'bgutil-rs' not in yt._managed_processes

    # AutoReload._work_free() must treat active track_yt_dlp_job() as busy and become free once it exits
    empty_cwd = tmp_path / 'empty_cwd'
    empty_cwd.mkdir()
    monkeypatch.chdir(empty_cwd)
    with yt.track_yt_dlp_job():
        assert yt.has_active_yt_dlp_jobs() is True
        assert reload_mod.AutoReload._work_free() is False
    assert yt.has_active_yt_dlp_jobs() is False
    assert reload_mod.AutoReload._work_free() is True


def test_reload_restart_cleans_up_managed_processes(tmp_path, monkeypatch):
    import types
    import biliup.common.reload as reload_mod

    cleaned = []
    monkeypatch.setattr(yt, '_cleanup_managed_processes', lambda: cleaned.append(True))
    monkeypatch.setattr(reload_mod, '_cleanup_own_pidfile', lambda *a, **kw: None)
    monkeypatch.setattr(reload_mod.subprocess, 'Popen', lambda *a, **kw: MagicMock())
    monkeypatch.setattr(reload_mod.os, 'execv', lambda *a, **kw: None)

    reload_mod._restart_process()
    assert cleaned == [True]

    # AutoReload._iter_module_files must skip managed yt-dlp override files
    override_file = yt._get_yt_dlp_override_dir() / 'yt_dlp' / '__init__.py'
    override_file.parent.mkdir(parents=True, exist_ok=True)
    override_file.write_text('# override\n', encoding='utf-8')
    fake_mod = types.ModuleType('yt_dlp_test_override_skip')
    fake_mod.__file__ = str(override_file)
    monkeypatch.setitem(sys.modules, 'yt_dlp_test_override_skip', fake_mod)
    watched = [os.path.normcase(os.path.abspath(p)) for p in reload_mod.AutoReload._iter_module_files()]
    assert os.path.normcase(str(override_file.resolve())) not in watched


def test_web_youtube_endpoints_post_validation_502_on_upstream_valueerror_and_cleanup(monkeypatch):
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

            # GET with proxy query param rejected with 400 (credentials must not be in URL/access log)
            req_get_proxy = make_mocked_request('GET', '/v1/youtube/yt-dlp/check-update?proxy=http://127.0.0.1:7890')
            resp_get_proxy = await biliup_web.youtube_check_yt_dlp_update(req_get_proxy)
            assert resp_get_proxy.status == 400

            # POST with invalid proxy scheme returns HTTP 400
            req_bad = make_mocked_request('POST', '/v1/youtube/yt-dlp/check-update')
            req_bad.json = lambda: asyncio.sleep(0, result={'proxy': 'ftp://127.0.0.1:21'})
            resp_bad = await biliup_web.youtube_check_yt_dlp_update(req_bad)
            assert resp_bad.status == 400

            # POST with explicit empty proxy overrides saved proxy!
            req_cleared = make_mocked_request('POST', '/v1/youtube/yt-dlp/check-update')
            req_cleared.json = lambda: asyncio.sleep(0, result={'proxy': ''})
            resp_cleared = await biliup_web.youtube_check_yt_dlp_update(req_cleared)
            assert resp_cleared.status == 200
            assert seen_proxy['check'] == ''

            # Valid proxy on POST update
            req_update = make_mocked_request('POST', '/v1/youtube/yt-dlp/update')
            req_update.json = lambda: asyncio.sleep(0, result={'proxy': 'socks5h://127.0.0.1:10808'})
            resp_update = await biliup_web.youtube_update_yt_dlp(req_update)
            assert resp_update.status == 200
            assert json.loads(resp_update.text)['updated'] is True
            assert seen_proxy['update'] == 'socks5h://127.0.0.1:10808'

            # Upstream ValueError (e.g. SHA256 mismatch) MUST return 502, NOT 400!
            monkeypatch.setattr(yt, 'update_yt_dlp', lambda cfg=None: (_ for _ in ()).throw(ValueError('SHA256 校验失败')))
            req_sha_err = make_mocked_request('POST', '/v1/youtube/yt-dlp/update')
            req_sha_err.json = lambda: asyncio.sleep(0, result={})
            resp_sha_err = await biliup_web.youtube_update_yt_dlp(req_sha_err)
            assert resp_sha_err.status == 502

            # Exception paths return clean 500/502 JSON without NameError on logger
            monkeypatch.setattr(yt, 'get_youtube_tools_status', lambda cfg=None: (_ for _ in ()).throw(RuntimeError('boom')))
            resp_err_status = await biliup_web.youtube_tools_status(make_mocked_request('GET', '/v1/youtube/tools/status'))
            assert resp_err_status.status == 500
            assert 'error' in json.loads(resp_err_status.text)

            monkeypatch.setattr(yt, 'check_yt_dlp_update', lambda cfg=None: (_ for _ in ()).throw(RuntimeError('net err')))
            resp_err_check = await biliup_web.youtube_check_yt_dlp_update(make_mocked_request('GET', '/v1/youtube/yt-dlp/check-update'))
            assert resp_err_check.status == 502
            assert 'error' in json.loads(resp_err_check.text)

            # Verify create_app().on_cleanup invokes _cleanup_managed_processes cleanly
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
