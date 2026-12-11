import asyncio
import hashlib
import io
import json
import logging
import os
import stat
import sys
import tarfile
import threading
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
    monkeypatch.setattr(yt, '_active_yt_dlp_jobs', 0)
    monkeypatch.setattr(yt, '_pending_yt_dlp_reload', False)
    monkeypatch.setattr(yt, '_pending_override_swap', None)
    monkeypatch.setattr(yt, '_pending_obsolete_cleanup', None)
    monkeypatch.setattr(yt, '_pending_sys_path_target', yt._SYS_PATH_TARGET_UNSET)
    monkeypatch.setattr(yt, '_last_deferred_update_error', None)
    monkeypatch.setattr(yt, '_deno_download_backoff', None)
    monkeypatch.setattr(yt, '_pot_init_backoff', None)
    monkeypatch.setattr(yt, '_pot_config_epoch', 0)
    monkeypatch.setattr(yt, '_last_pot_reconcile_rev', 0)
    monkeypatch.setattr(yt, '_pot_shutting_down', False)
    monkeypatch.setattr(yt, '_next_pot_flight_id', 0)
    yt._in_flight_pot_configs.clear()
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
    with yt._managed_procs_lock:
        yt._pot_config_epoch = 0
        yt._last_pot_reconcile_rev = 0
        yt._pot_shutting_down = False
        yt._next_pot_flight_id = 0
        yt._in_flight_pot_configs.clear()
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

    real_rename = yt.os.rename
    calls = {'n': 0}

    def _failing_rename(src, dst):
        calls['n'] += 1
        if calls['n'] == 1:
            return real_rename(src, dst)
        raise OSError('disk full')

    monkeypatch.setattr(yt.os, 'rename', _failing_rename)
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
    monkeypatch.setattr(yt, '_get_bgutil_plugin_version', lambda: '0.1.5')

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
    monkeypatch.setattr(yt, '_wait_for_pot_server', lambda url, proc, timeout=20.0: (True, '2.0.2'))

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
    # Clear init backoff before verifying recovery on the same config in this test
    yt._pot_init_backoff = None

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
    monkeypatch.setattr(yt, '_ping_pot_server', lambda url, timeout=2.0: (True, '2.0.2'))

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
    monkeypatch.setattr(yt, '_probe_binary_version', lambda path, args=None: 'bgutil-pot 0.2.0')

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
    monkeypatch.setattr(yt, '_get_bgutil_plugin_version', lambda: '0.2.0')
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
    monkeypatch.setattr(yt, '_get_bgutil_plugin_version', lambda: '0.2.0')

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
    monkeypatch.setattr(yt, '_get_bgutil_plugin_version', lambda: '2.0.2')
    monkeypatch.setattr(yt, '_ping_pot_server', lambda url, timeout=2.0: (ext_ping_urls.append(url) or True, '2.0.0'))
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

    monkeypatch.setattr(
        yt,
        '_atomic_replace_dir',
        lambda src, dst, defer_cleanup=False: (_ for _ in ()).throw(OSError('locked')),
    )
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
    monkeypatch.setattr(yt, '_get_bgutil_plugin_version', lambda: '0.2.0')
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
    import biliup.app as app_mod

    monkeypatch.setattr(app_mod, 'pending_download_urls', set())
    monkeypatch.setitem(app_mod.context, 'url_upload_count', {})
    monkeypatch.setitem(app_mod.context, 'upload_filename', [])
    monkeypatch.setitem(app_mod.context, 'PluginInfo', None)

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


def test_concurrent_activate_during_deferred_replace_window_preserves_override_and_single_finder(
    tmp_path, monkeypatch
):
    tools_dir = tmp_path / 'youtube_tools'
    override_dir = tools_dir / 'yt-dlp'
    (override_dir / 'yt_dlp').mkdir(parents=True)
    (override_dir / 'yt_dlp' / '__init__.py').write_text('__version__ = "2026.12.10"\n', encoding='utf-8')
    yt._write_manifest(override_dir / 'manifest.json', {'yt_dlp_version': '2026.12.10', 'yt_dlp_ejs_version': '0.9.0'})

    staging_dir = tools_dir / '.yt-dlp-staging-next'
    (staging_dir / 'yt_dlp').mkdir(parents=True)
    (staging_dir / 'yt_dlp' / '__init__.py').write_text('__version__ = "2026.12.25"\n', encoding='utf-8')
    yt._write_manifest(staging_dir / 'manifest.json', {'yt_dlp_version': '2026.12.25', 'yt_dlp_ejs_version': '0.9.2'})

    monkeypatch.setattr(yt, 'get_builtin_yt_dlp_version', lambda tools_dir=None: '2026.12.06')
    monkeypatch.setattr(yt, 'get_builtin_ejs_version', lambda tools_dir=None: '0.9.0')

    yt.activate_yt_dlp_override(tools_dir)

    real_replace = yt._atomic_replace_dir
    in_window = threading.Event()
    finish_replace = threading.Event()
    concurrent_results = []

    def _paused_replace(src, dst, defer_cleanup=False):
        # Signal right when target_dir is temporarily absent between backup move and staging move
        backup = dst.parent / f'.{dst.name}.bak-window-test'
        if dst.exists():
            yt.shutil.move(str(dst), str(backup))
        in_window.set()
        finish_replace.wait(timeout=3.0)
        if backup.exists() and not dst.exists():
            yt.shutil.move(str(backup), str(dst))
        return real_replace(src, dst, defer_cleanup=defer_cleanup)

    monkeypatch.setattr(yt, '_atomic_replace_dir', _paused_replace)

    real_lock = yt._active_jobs_lock
    act_waiting_on_lock = threading.Event()
    t_act = None

    class _SpyActiveJobsLock:
        def __enter__(self):
            if t_act is not None and threading.current_thread() is t_act and not finish_replace.is_set():
                act_waiting_on_lock.set()
            return real_lock.__enter__()

        def __exit__(self, exc_type, exc, tb):
            return real_lock.__exit__(exc_type, exc, tb)

        def acquire(self, *args, **kwargs):
            return real_lock.acquire(*args, **kwargs)

        def release(self):
            return real_lock.release()

        def locked(self):
            return real_lock.locked()

    monkeypatch.setattr(yt, '_active_jobs_lock', _SpyActiveJobsLock())

    def _run_job():
        with yt.track_yt_dlp_job():
            yt._pending_override_swap = (staging_dir, override_dir)

    def _concurrent_activate():
        assert in_window.wait(timeout=3.0)
        concurrent_results.append(yt.activate_yt_dlp_override(tools_dir))

    t_job = threading.Thread(target=_run_job)
    t_act = threading.Thread(target=_concurrent_activate)
    t_job.start()
    assert in_window.wait(timeout=3.0)
    t_act.start()
    assert act_waiting_on_lock.wait(timeout=3.0)
    assert t_act.is_alive()
    finish_replace.set()
    t_job.join(timeout=5.0)
    t_act.join(timeout=5.0)

    assert not t_job.is_alive()
    assert not t_act.is_alive()
    assert len(concurrent_results) == 1
    assert concurrent_results[0]['source'] == 'override'
    assert concurrent_results[0]['current_version'] == '2026.12.25'
    assert yt._active_override_path == str(override_dir.resolve())
    finders = [f for f in sys.meta_path if isinstance(f, yt._YtDlpOverrideFinder)]
    assert len(finders) == 1
    assert sys.path.count(str(override_dir.resolve())) == 1


def test_activate_yt_dlp_override_defers_sys_path_and_eviction_while_job_active(tmp_path, monkeypatch):
    import types

    tools_dir = tmp_path / 'youtube_tools'
    override_dir = tools_dir / 'yt-dlp'
    (override_dir / 'yt_dlp').mkdir(parents=True)
    (override_dir / 'yt_dlp' / '__init__.py').write_text('__version__ = "2026.12.20"\n', encoding='utf-8')
    yt._write_manifest(override_dir / 'manifest.json', {'yt_dlp_version': '2026.12.20', 'yt_dlp_ejs_version': '0.9.1'})

    monkeypatch.setattr(yt, 'get_builtin_yt_dlp_version', lambda tools_dir=None: '2026.12.06')
    monkeypatch.setattr(yt, 'get_builtin_ejs_version', lambda tools_dir=None: '0.9.0')

    fake_yt = types.ModuleType('yt_dlp')
    fake_yt_sub = types.ModuleType('yt_dlp.utils')
    monkeypatch.setitem(sys.modules, 'yt_dlp', fake_yt)
    monkeypatch.setitem(sys.modules, 'yt_dlp.utils', fake_yt_sub)

    # Active job: switching from builtin -> override must NOT mutate sys.meta_path/sys.path/sys.modules mid-job
    with yt.track_yt_dlp_job():
        state = yt.activate_yt_dlp_override(tools_dir)
        assert state['source'] == 'override'
        assert yt._active_override_path is None
        assert str(override_dir.resolve()) not in sys.path
        assert not any(isinstance(f, yt._YtDlpOverrideFinder) for f in sys.meta_path)
        assert 'yt_dlp' in sys.modules
        assert 'yt_dlp.utils' in sys.modules
        assert yt._pending_sys_path_target == override_dir
        assert yt._pending_yt_dlp_reload is True

    # Exiting job atomically applies sys.path/sys.meta_path switch and evicts modules
    assert yt._pending_sys_path_target is yt._SYS_PATH_TARGET_UNSET
    assert yt._pending_yt_dlp_reload is False
    assert yt._active_override_path == str(override_dir.resolve())
    assert sys.path[0] == str(override_dir.resolve())
    assert len([f for f in sys.meta_path if isinstance(f, yt._YtDlpOverrideFinder)]) == 1
    assert 'yt_dlp' not in sys.modules
    assert 'yt_dlp.utils' not in sys.modules

    # Reverse direction: removing override manifest during active job defers switch-back until idle
    monkeypatch.setitem(sys.modules, 'yt_dlp', fake_yt)
    (override_dir / 'manifest.json').unlink()
    with yt.track_yt_dlp_job():
        state_back = yt.activate_yt_dlp_override(tools_dir)
        assert state_back['source'] == 'builtin'
        assert yt._active_override_path == str(override_dir.resolve())
        assert sys.path[0] == str(override_dir.resolve())
        assert any(isinstance(f, yt._YtDlpOverrideFinder) for f in sys.meta_path)
        assert 'yt_dlp' in sys.modules
        assert yt._pending_sys_path_target is None

    assert yt._active_override_path is None
    assert str(override_dir.resolve()) not in sys.path
    assert not any(isinstance(f, yt._YtDlpOverrideFinder) for f in sys.meta_path)
    assert 'yt_dlp' not in sys.modules


def test_obsolete_override_cleanup_preserves_higher_pending_swap_and_marker(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    override_dir = tools_dir / 'yt-dlp'
    (override_dir / 'yt_dlp').mkdir(parents=True)
    (override_dir / 'yt_dlp' / '__init__.py').write_text('__version__ = "2026.12.10"\n', encoding='utf-8')
    yt._write_manifest(override_dir / 'manifest.json', {'yt_dlp_version': '2026.12.10', 'yt_dlp_ejs_version': '0.9.0'})

    monkeypatch.setattr(yt, 'get_builtin_yt_dlp_version', lambda tools_dir=None: '2026.12.20')
    monkeypatch.setattr(yt, 'get_builtin_ejs_version', lambda tools_dir=None: '0.9.1')

    yt_whl = _make_zip_bytes({'yt_dlp/__init__.py': b'__version__ = "2026.12.25"\n'})
    ejs_whl = _make_zip_bytes({'yt_dlp_ejs/__init__.py': b'__version__ = "0.9.2"\n'})
    pypi_latest = {'ver': '2026.12.25'}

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
                return FakeResp(
                    json_data={
                        'info': {
                            'version': pypi_latest['ver'],
                            'requires_dist': ['yt-dlp-ejs==0.9.2'],
                        },
                        'urls': [{
                            'packagetype': 'bdist_wheel',
                            'filename': f'yt_dlp-{pypi_latest["ver"]}-py3-none-any.whl',
                            'url': 'https://files.pythonhosted.org/yt_dlp.whl',
                            'digests': {'sha256': hashlib.sha256(yt_whl).hexdigest()},
                        }],
                    }
                )
            if 'yt-dlp-ejs/' in url:
                return FakeResp(
                    json_data={
                        'info': {'version': '0.9.2'},
                        'urls': [{
                            'packagetype': 'bdist_wheel',
                            'filename': 'yt_dlp_ejs-0.9.2-py3-none-any.whl',
                            'url': 'https://files.pythonhosted.org/yt_dlp_ejs.whl',
                            'digests': {'sha256': hashlib.sha256(ejs_whl).hexdigest()},
                        }],
                    }
                )
            if url.endswith('yt_dlp.whl'):
                return FakeResp(content=yt_whl)
            if url.endswith('yt_dlp_ejs.whl'):
                return FakeResp(content=ejs_whl)
            raise AssertionError(f'unexpected url: {url}')

    monkeypatch.setattr(yt, '_build_requests_session', lambda proxy=None: FakeSession())

    marker_path = yt._get_pending_update_marker_path(override_dir)
    with yt.track_yt_dlp_job():
        upd = yt.update_yt_dlp({}, tools_dir=tools_dir)
        assert upd['updated'] is True
        assert upd['reloaded'] is False
        assert yt._pending_override_swap is not None
        staged_dir = yt._pending_override_swap[0]
        assert staged_dir.exists()
        assert marker_path.is_file()

        # Status / activate checks while job is active must NOT wipe staged update or marker
        status = yt.get_youtube_tools_status({}, tools_dir=tools_dir)
        assert status['source'] == 'builtin'
        assert yt._pending_override_swap == (staged_dir, override_dir)
        assert yt._pending_obsolete_cleanup is None
        assert staged_dir.exists()
        assert marker_path.is_file()

        act = yt.activate_yt_dlp_override(tools_dir)
        assert act['source'] == 'builtin'
        assert yt._pending_override_swap == (staged_dir, override_dir)
        assert yt._pending_obsolete_cleanup is None
        assert staged_dir.exists()
        assert marker_path.is_file()

        # No-update branch in update_yt_dlp must also preserve higher pending swap
        pypi_latest['ver'] = '2026.12.20'
        upd_noop = yt.update_yt_dlp({}, tools_dir=tools_dir)
        assert upd_noop['updated'] is False
        assert yt._pending_override_swap == (staged_dir, override_dir)
        assert yt._pending_obsolete_cleanup is None
        assert staged_dir.exists()
        assert marker_path.is_file()

    # After active job exits, staged 2026.12.25 replaces old 2026.12.10 cleanly
    assert yt._pending_override_swap is None
    assert not marker_path.exists()
    assert yt.get_override_yt_dlp_info(tools_dir)['yt_dlp_version'] == '2026.12.25'
    final_state = yt.activate_yt_dlp_override(tools_dir)
    assert final_state['source'] == 'override'
    assert final_state['current_version'] == '2026.12.25'


def test_builtin_version_not_polluted_by_active_override_and_recovery_warms_ejs(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    override_dir = tools_dir / 'yt-dlp'
    (override_dir / 'yt_dlp').mkdir(parents=True)
    (override_dir / 'yt_dlp' / '__init__.py').write_text('__version__ = "99.0.0"\n', encoding='utf-8')
    (override_dir / 'yt_dlp' / 'version.py').write_text('__version__ = "99.0.0"\n', encoding='utf-8')
    (override_dir / 'yt_dlp_ejs').mkdir(parents=True)
    (override_dir / 'yt_dlp_ejs' / '__init__.py').write_text('__version__ = "9.9.9"\n', encoding='utf-8')
    yt._write_manifest(override_dir / 'manifest.json', {'yt_dlp_version': '99.0.0', 'yt_dlp_ejs_version': '9.9.9'})

    # When override is active and metadata lookup returns empty, fallback import must NOT cache override version
    monkeypatch.setattr(yt.importlib.metadata, 'distributions', lambda path=None: [])
    with yt._active_jobs_lock:
        yt._set_override_sys_path(override_dir)
    assert yt.get_builtin_yt_dlp_version(tools_dir) == '0'
    assert yt.get_builtin_ejs_version(tools_dir) == ''
    assert yt._cached_builtin_yt_dlp_version is None
    assert yt._cached_builtin_ejs_version is None

    # Persisted recovery pre-warms builtin ejs version before enabling override finder
    with yt._active_jobs_lock:
        yt._set_override_sys_path(None)
    yt.shutil.rmtree(override_dir, ignore_errors=True)
    persisted_staging = tools_dir / '.yt-dlp-staging-ejs-warm'
    (persisted_staging / 'yt_dlp').mkdir(parents=True)
    (persisted_staging / 'yt_dlp' / '__init__.py').write_text('__version__ = "2026.12.28"\n', encoding='utf-8')
    (persisted_staging / 'yt_dlp_ejs').mkdir(parents=True)
    (persisted_staging / 'yt_dlp_ejs' / '__init__.py').write_text('__version__ = "9.9.9"\n', encoding='utf-8')
    yt._write_manifest(persisted_staging / 'manifest.json', {'yt_dlp_version': '2026.12.28', 'yt_dlp_ejs_version': '9.9.9'})
    yt._write_pending_update_marker(override_dir, persisted_staging, '2026.12.28', '9.9.9')

    ejs_probe_calls = []
    monkeypatch.setattr(
        yt,
        'get_builtin_ejs_version',
        lambda td=None: (ejs_probe_calls.append(yt._active_override_finder), '0.9.0')[1],
    )
    monkeypatch.setattr(yt, 'get_builtin_yt_dlp_version', lambda td=None: '2026.12.06')
    state = yt.activate_yt_dlp_override(tools_dir)
    assert state['source'] == 'override'
    assert ejs_probe_calls[0] is None


def test_mirror_refuses_checksum_fallback_and_aborts_deno_and_bgutil_rs_download(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    monkeypatch.setattr(yt.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(yt.platform, 'machine', lambda: 'x86_64')
    monkeypatch.setattr(yt, '_find_system_binary', lambda name: None)

    requested_urls = []

    class FailingSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            requested_urls.append(url)
            raise ConnectionError('upstream unreachable')

    download_called = []
    monkeypatch.setattr(yt, '_build_requests_session', lambda proxy=None: FailingSession())
    monkeypatch.setattr(yt, '_download_file', lambda *a, **kw: download_called.append(a))

    mirror_cfg = {'youtube_github_mirror': 'https://gh-proxy.com'}
    with pytest.raises(RuntimeError, match='SHA256'):
        yt._ensure_managed_deno(mirror_cfg, tools_dir=tools_dir)
    with pytest.raises(RuntimeError, match='SHA256'):
        yt._ensure_bgutil_rs_binary(mirror_cfg, tools_dir=tools_dir)

    assert requested_urls
    assert all('gh-proxy.com' not in u for u in requested_urls)
    assert download_called == []

    # Deno API asset.digest provides official SHA256 even when .sha256sum is not queried
    deno_zip = _make_zip_bytes({'deno': b'fake-deno-bin'})
    deno_sha = hashlib.sha256(deno_zip).hexdigest()

    class ApiDigestSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            resp = MagicMock()
            if url == yt.DENO_LATEST_API:
                resp.status_code = 200
                resp.json.return_value = {
                    'assets': [{
                        'name': 'deno-x86_64-unknown-linux-gnu.zip',
                        'browser_download_url': 'https://github.com/denoland/deno/releases/download/v2.9.9/deno-x86_64-unknown-linux-gnu.zip',
                        'digest': f'sha256:{deno_sha}',
                    }]
                }
            else:
                resp.status_code = 404
            return resp

    yt._deno_download_backoff = None
    dl_records = []

    def _fake_dl(url, dest, proxy=None, expected_sha256=None, timeout=120):
        dl_records.append((url, expected_sha256))
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(deno_zip)
        return dest

    monkeypatch.setattr(yt, '_build_requests_session', lambda proxy=None: ApiDigestSession())
    monkeypatch.setattr(yt, '_download_file', _fake_dl)
    monkeypatch.setattr(yt, '_probe_binary_version', lambda path, args=None: 'deno 2.9.9')

    rt = yt._ensure_managed_deno(mirror_cfg, tools_dir=tools_dir)
    assert rt.downloaded is True
    assert dl_records[0][0].startswith('https://gh-proxy.com/https://github.com/denoland/deno/')
    assert dl_records[0][1] == deno_sha


def test_windows_amd64_bgutil_rs_asset_matching_exe_selection_and_cache_probe(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    monkeypatch.setattr(yt.platform, 'system', lambda: 'Windows')
    monkeypatch.setattr(yt.platform, 'machine', lambda: 'AMD64')

    assets = [
        {
            'name': 'bgutil-pot-x86_64-apple-darwin.zip',
            'browser_download_url': 'https://github.com/x/darwin.zip',
            'digest': 'sha256:' + '1' * 64,
        },
        {
            'name': 'bgutil-pot-x86_64-unknown-linux-gnu.tar.gz',
            'browser_download_url': 'https://github.com/x/linux.tar.gz',
            'digest': 'sha256:' + '2' * 64,
        },
        {
            'name': 'bgutil-pot-x86_64-pc-windows-msvc.zip',
            'browser_download_url': 'https://github.com/x/win.zip',
            'digest': 'sha256:' + '3' * 64,
        },
    ]
    picked_name, picked_url, picked_sha = yt._match_bgutil_rs_asset_name(assets)
    assert picked_name == 'bgutil-pot-x86_64-pc-windows-msvc.zip'
    assert picked_url == 'https://github.com/x/win.zip'
    assert picked_sha == '3' * 64

    # Corrupt/empty cached binary must trigger re-download, and zip extraction prefers .exe over .pdb
    cached_bin = tools_dir / 'bgutil-rs' / 'bgutil-pot.exe'
    cached_bin.parent.mkdir(parents=True)
    cached_bin.write_bytes(b'')

    win_zip = _make_zip_bytes({
        'bgutil-pot.pdb': b'debug-symbols',
        'bgutil-pot.exe': b'real-win-exe',
    })
    win_sha = hashlib.sha256(win_zip).hexdigest()

    class WinSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {
                'tag_name': 'v0.3.0',
                'assets': [{
                    'name': 'bgutil-pot-x86_64-pc-windows-msvc.zip',
                    'browser_download_url': 'https://github.com/x/bgutil-pot-x86_64-pc-windows-msvc.zip',
                    'digest': f'sha256:{win_sha}',
                }],
            }
            return resp

    monkeypatch.setattr(yt, '_build_requests_session', lambda proxy=None: WinSession())
    monkeypatch.setattr(
        yt,
        '_download_file',
        lambda url, dest, proxy=None, expected_sha256=None, timeout=120: (
            dest.parent.mkdir(parents=True, exist_ok=True),
            dest.write_bytes(win_zip),
            dest,
        )[2],
    )
    monkeypatch.setattr(yt, '_probe_binary_version', lambda path, args=None: 'bgutil-pot 0.3.0')

    bin_path, downloaded = yt._ensure_bgutil_rs_binary({}, tools_dir=tools_dir)
    assert downloaded is True
    assert bin_path.read_bytes() == b'real-win-exe'


def test_windows_subprocesses_force_utf8_replace_and_create_no_window(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    monkeypatch.setattr(yt.platform, 'system', lambda: 'Windows')
    monkeypatch.setattr(yt.subprocess, 'CREATE_NO_WINDOW', 0x08000000, raising=False)

    run_calls = []

    def _capture_run(cmd, **kwargs):
        run_calls.append((cmd, kwargs))
        res = MagicMock()
        res.returncode = 0
        res.stdout = 'deno 2.9.8\n'
        return res

    monkeypatch.setattr(yt.subprocess, 'run', _capture_run)

    ver = yt._probe_binary_version('deno.exe', args=['--version'])
    assert ver == 'deno 2.9.8'
    assert run_calls[0][1]['encoding'] == 'utf-8'
    assert run_calls[0][1]['errors'] == 'replace'
    assert run_calls[0][1]['creationflags'] == 0x08000000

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

    repo_zip = _make_zip_bytes({
        'bgutil-ytdlp-pot-provider-2.0.2/server/src/main.ts': b'program.option("-H, --host <HOST>");\n',
        'bgutil-ytdlp-pot-provider-2.0.2/server/deno.json': b'{}\n',
    })
    monkeypatch.setattr(yt, '_build_requests_session', lambda proxy=None: FakeSession())
    monkeypatch.setattr(
        yt,
        '_download_file',
        lambda url, dest, proxy=None, expected_sha256=None, timeout=120: (
            dest.parent.mkdir(parents=True, exist_ok=True),
            dest.write_bytes(repo_zip),
            dest,
        )[2],
    )

    server_dir, created = yt._ensure_bgutil_deno_server_dir('deno.exe', cfg={}, tools_dir=tools_dir)
    assert created is True
    assert (server_dir / 'src' / 'main.ts').is_file()
    assert len(run_calls) >= 2
    install_kwargs = run_calls[-1][1]
    assert install_kwargs['encoding'] == 'utf-8'
    assert install_kwargs['errors'] == 'replace'
    assert install_kwargs['creationflags'] == 0x08000000


def test_pot_provider_backoff_proxy_change_restarts_and_sets_upper_lower_proxy_env(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    rs_bin = tools_dir / 'bgutil-rs' / 'bgutil-pot'
    rs_bin.parent.mkdir(parents=True)
    rs_bin.write_bytes(b'bin')

    rs_calls = {'n': 0}

    def _fake_rs(cfg=None, td=None):
        rs_calls['n'] += 1
        if rs_calls['n'] == 1:
            raise RuntimeError('github timeout')
        return rs_bin, False

    monkeypatch.setattr(yt, '_ensure_bgutil_rs_binary', _fake_rs)
    monkeypatch.setattr(yt, '_get_bgutil_plugin_version', lambda: '0.3.0')
    monkeypatch.setenv('http_proxy', 'http://stale-host-proxy:1111')
    monkeypatch.setenv('https_proxy', 'http://stale-host-proxy:1111')
    monkeypatch.setenv('all_proxy', 'http://stale-host-proxy:1111')

    # 1) Initial failure enters backoff; second call with same config does not re-attempt
    info_fail1 = yt.ensure_pot_provider(
        {'youtube_pot_provider': 'bgutil-rs', 'youtube_pot_server_url': 'http://127.0.0.1:4416'},
        tools_dir=tools_dir,
    )
    assert info_fail1.available is False
    assert rs_calls['n'] == 1

    info_fail2 = yt.ensure_pot_provider(
        {'youtube_pot_provider': 'bgutil-rs', 'youtube_pot_server_url': 'http://127.0.0.1:4416'},
        tools_dir=tools_dir,
    )
    assert info_fail2.available is False
    assert '冷却退避' in info_fail2.error
    assert rs_calls['n'] == 1

    # 2) Changing youtube_tool_proxy immediately bypasses backoff and injects both upper/lower env vars
    spawned_envs = []
    procs = []

    def _fake_popen(cmd, **kwargs):
        spawned_envs.append(dict(kwargs.get('env') or {}))
        p = MagicMock()
        p.pid = 70000 + len(procs)
        p.poll.return_value = None
        procs.append(p)
        return p

    monkeypatch.setattr(yt.subprocess, 'Popen', _fake_popen)
    monkeypatch.setattr(yt, '_ping_pot_server', lambda url, timeout=2.0: (bool(procs), '0.3.0' if procs else ''))
    monkeypatch.setattr(yt, '_wait_for_pot_server', lambda url, proc, timeout=20.0: (True, '0.3.0'))

    info_proxy1 = yt.ensure_pot_provider(
        {
            'youtube_pot_provider': 'bgutil-rs',
            'youtube_pot_server_url': 'http://127.0.0.1:4416',
            'youtube_tool_proxy': 'http://127.0.0.1:7890',
        },
        tools_dir=tools_dir,
    )
    assert info_proxy1.available is True
    assert info_proxy1.started is True
    assert rs_calls['n'] == 2
    for key in ('HTTP_PROXY', 'http_proxy', 'HTTPS_PROXY', 'https_proxy', 'ALL_PROXY', 'all_proxy'):
        assert spawned_envs[0][key] == 'http://127.0.0.1:7890'

    # 3) Changing proxy again stops old managed process and respawns with updated upper/lower proxy vars
    info_proxy2 = yt.ensure_pot_provider(
        {
            'youtube_pot_provider': 'bgutil-rs',
            'youtube_pot_server_url': 'http://127.0.0.1:4416',
            'youtube_tool_proxy': 'socks5h://127.0.0.1:10808',
        },
        tools_dir=tools_dir,
    )
    assert info_proxy2.available is True
    assert info_proxy2.started is True
    procs[0].terminate.assert_called_once()
    for key in ('HTTP_PROXY', 'http_proxy', 'HTTPS_PROXY', 'https_proxy', 'ALL_PROXY', 'all_proxy'):
        assert spawned_envs[1][key] == 'socks5h://127.0.0.1:10808'

    # 4) Changing deno_path for bgutil-deno stops old managed process and respawns with new deno binary
    yt._stop_managed_processes()
    monkeypatch.setattr(yt, '_get_bgutil_plugin_version', lambda: '2.0.2')
    deno1 = tmp_path / 'deno-1'
    deno2 = tmp_path / 'deno-2'
    deno1.write_bytes(b'd1')
    deno2.write_bytes(b'd2')
    server_dir = tools_dir / 'bgutil-deno' / 'server'
    (server_dir / 'src').mkdir(parents=True, exist_ok=True)
    (server_dir / 'src' / 'main.ts').write_text('program.option("--host <HOST>");\n', encoding='utf-8')
    monkeypatch.setattr(yt, '_probe_binary_version', lambda path, args=None: 'deno 2.9.8')
    deno_cmds = []
    deno_procs = []

    def _fake_deno_popen(cmd, **kwargs):
        deno_cmds.append(cmd)
        p = MagicMock()
        p.pid = 71000 + len(deno_procs)
        p.poll.return_value = None
        deno_procs.append(p)
        return p

    monkeypatch.setattr(yt.subprocess, 'Popen', _fake_deno_popen)
    monkeypatch.setattr(yt, '_ping_pot_server', lambda url, timeout=2.0: (bool(deno_procs), '2.0.2' if deno_procs else ''))
    monkeypatch.setattr(yt, '_wait_for_pot_server', lambda url, proc, timeout=20.0: (True, '2.0.2'))

    d_info1 = yt.ensure_pot_provider(
        {
            'youtube_pot_provider': 'bgutil-deno',
            'youtube_pot_server_url': 'http://127.0.0.1:4416',
            'youtube_js_runtime_path': str(deno1),
        },
        tools_dir=tools_dir,
    )
    assert d_info1.available is True
    assert deno_cmds[0][0] == str(deno1.resolve())

    d_info2 = yt.ensure_pot_provider(
        {
            'youtube_pot_provider': 'bgutil-deno',
            'youtube_pot_server_url': 'http://127.0.0.1:4416',
            'youtube_js_runtime_path': str(deno2),
        },
        tools_dir=tools_dir,
    )
    assert d_info2.available is True
    assert d_info2.started is True
    deno_procs[0].terminate.assert_called_once()
    assert deno_cmds[1][0] == str(deno2.resolve())


def test_ensure_managed_deno_stops_bgutil_deno_before_replacing_existing_dir(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    monkeypatch.setattr(yt.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(yt.platform, 'machine', lambda: 'x86_64')
    monkeypatch.setattr(yt, '_find_system_binary', lambda name: None)

    deno_dir = tools_dir / 'deno'
    deno_dir.mkdir(parents=True)
    old_deno = deno_dir / 'deno'
    old_deno.write_bytes(b'old-deno')

    deno_zip = _make_zip_bytes({'deno': b'new-deno-binary'})
    deno_sha = hashlib.sha256(deno_zip).hexdigest()

    class ApiSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {
                'assets': [{
                    'name': 'deno-x86_64-unknown-linux-gnu.zip',
                    'browser_download_url': 'https://github.com/denoland/deno/releases/download/v2.9.9/deno-x86_64-unknown-linux-gnu.zip',
                    'digest': f'sha256:{deno_sha}',
                }]
            }
            return resp

    monkeypatch.setattr(yt, '_build_requests_session', lambda proxy=None: ApiSession())
    monkeypatch.setattr(
        yt,
        '_download_file',
        lambda url, dest, proxy=None, expected_sha256=None, timeout=120: (
            dest.parent.mkdir(parents=True, exist_ok=True),
            dest.write_bytes(deno_zip),
            dest,
        )[2],
    )
    monkeypatch.setattr(
        yt,
        '_probe_binary_version',
        lambda path, args=None: 'deno 1.0.0' if 'old-deno' in Path(path).read_bytes().decode('utf-8', 'ignore') else 'deno 2.9.9',
    )

    events = []
    bg_deno_proc = MagicMock()
    bg_deno_proc.poll.return_value = None
    bg_deno_proc.terminate.side_effect = lambda: events.append('stop-bgutil-deno')
    bg_rs_proc = MagicMock()
    bg_rs_proc.poll.return_value = None

    with yt._managed_procs_lock:
        yt._managed_processes['bgutil-deno'] = (('http://127.0.0.1:4416', '', str(old_deno)), bg_deno_proc)
        yt._managed_processes['bgutil-rs'] = (('http://127.0.0.1:4417', '', ''), bg_rs_proc)

    real_replace = yt._atomic_replace_dir

    def _spy_replace(src, dst):
        assert 'bgutil-deno' not in yt._managed_processes
        events.append('atomic-replace')
        return real_replace(src, dst)

    monkeypatch.setattr(yt, '_atomic_replace_dir', _spy_replace)

    rt = yt._ensure_managed_deno({}, tools_dir=tools_dir)
    assert rt.downloaded is True
    assert events == ['stop-bgutil-deno', 'atomic-replace']
    assert 'bgutil-deno' not in yt._managed_processes
    bg_deno_proc.terminate.assert_called_once()
    bg_rs_proc.terminate.assert_not_called()
    assert Path(rt.path).read_bytes() == b'new-deno-binary'

    # Back-to-back _atomic_replace_dir failures in the same millisecond generate distinct backup names
    monkeypatch.setattr(yt.time, 'time', lambda: 1700000000.0)
    monkeypatch.setattr(yt, '_atomic_replace_dir', real_replace)
    real_rename = yt.os.rename
    t1 = tmp_path / 't1'
    s1 = tmp_path / 's1'
    t1.mkdir()
    s1.mkdir()
    (t1 / 'v.txt').write_text('v1', encoding='utf-8')
    monkeypatch.setattr(
        yt.os,
        'rename',
        lambda src, dst: real_rename(src, dst) if Path(src) == t1 else (_ for _ in ()).throw(OSError('fail')),
    )
    with pytest.raises(OSError, match='fail'):
        yt._atomic_replace_dir(s1, t1)
    t1.mkdir()
    (t1 / 'v.txt').write_text('v2', encoding='utf-8')
    with pytest.raises(OSError, match='fail'):
        yt._atomic_replace_dir(s1, t1)
    backups = sorted(tmp_path.glob('.t1.bak-1700000000000-*'))
    assert len(backups) == 2
    assert backups[0].name != backups[1].name
    assert {b.joinpath('v.txt').read_text(encoding='utf-8') for b in backups} == {'v1', 'v2'}


def test_bgutil_major_version_mismatch_and_bgutil_rs_incompatibility_rejected(tmp_path, monkeypatch):
    import importlib.metadata as importlib_metadata
    import types

    tools_dir = tmp_path / 'youtube_tools'

    # 1) _get_bgutil_plugin_version prefers importlib.metadata and falls back to plugin module attributes
    assert yt._extract_major_version(yt._get_bgutil_plugin_version()) == 2
    monkeypatch.setattr(
        importlib_metadata,
        'version',
        lambda pkg: (_ for _ in ()).throw(importlib_metadata.PackageNotFoundError(pkg)),
    )
    fake_plugin_mod = types.SimpleNamespace(__version__='2.4.0')
    monkeypatch.setitem(sys.modules, 'yt_dlp_plugins.extractor.getpot_bgutil', fake_plugin_mod)
    assert yt._get_bgutil_plugin_version() == '2.4.0'

    # 2) external server returning incompatible major version (1.2.2 vs 2.4.0) MUST NOT be available
    monkeypatch.setattr(yt, '_ping_pot_server', lambda url, timeout=2.0: (True, '1.2.2'))
    ext_bad = yt.ensure_pot_provider(
        {'youtube_pot_provider': 'external', 'youtube_pot_server_url': 'http://127.0.0.1:4416'},
        tools_dir=tools_dir,
    )
    assert ext_bad.available is False
    assert ext_bad.version == '1.2.2'
    assert '不匹配' in ext_bad.error

    # 3) bgutil-deno server returning incompatible major version stops spawned proc and rejects available=True
    deno_bin = tmp_path / 'deno'
    deno_bin.write_bytes(b'd')
    server_dir = tools_dir / 'bgutil-deno' / 'server'
    (server_dir / 'src').mkdir(parents=True, exist_ok=True)
    (server_dir / 'src' / 'main.ts').write_text('program.option("--host <HOST>");\n', encoding='utf-8')
    monkeypatch.setattr(yt, '_probe_binary_version', lambda path, args=None: 'deno 2.9.8')
    spawned = []

    def _fake_popen(cmd, **kwargs):
        p = MagicMock()
        p.pid = 72000 + len(spawned)
        p.poll.return_value = None
        spawned.append(p)
        return p

    monkeypatch.setattr(yt.subprocess, 'Popen', _fake_popen)
    monkeypatch.setattr(yt, '_ping_pot_server', lambda url, timeout=2.0: (False, ''))
    monkeypatch.setattr(yt, '_wait_for_pot_server', lambda url, proc, timeout=20.0: (True, '1.2.2'))

    deno_bad = yt.ensure_pot_provider(
        {
            'youtube_pot_provider': 'bgutil-deno',
            'youtube_pot_server_url': 'http://127.0.0.1:4416',
            'youtube_js_runtime_path': str(deno_bin),
        },
        tools_dir=tools_dir,
    )
    assert deno_bad.available is False
    assert '不匹配' in deno_bad.error
    assert 'bgutil-deno' not in yt._managed_processes
    spawned[0].terminate.assert_called_once()

    # 4) Built-in Brainicism 2.x plugin intercepts bgutil-rs without downloading or spawning
    dl_called = []
    monkeypatch.setattr(yt, '_ensure_bgutil_rs_binary', lambda cfg, td=None: dl_called.append(True))
    stale_proc = MagicMock()
    stale_proc.poll.return_value = None
    with yt._managed_procs_lock:
        yt._managed_processes['bgutil-deno'] = (('http://127.0.0.1:4416', '', str(deno_bin)), stale_proc)

    rs_blocked = yt.ensure_pot_provider(
        {'youtube_pot_provider': 'bgutil-rs', 'youtube_pot_server_url': 'http://127.0.0.1:4416'},
        tools_dir=tools_dir,
    )
    assert rs_blocked.available is False
    assert '不兼容' in rs_blocked.error
    assert dl_called == []
    stale_proc.terminate.assert_called_once()

    opts = yt.build_youtube_ydl_opts(
        {},
        cfg={
            'youtube_ejs_runtime': 'none',
            'youtube_pot_provider': 'bgutil-rs',
        },
        for_download=False,
        tools_dir=tools_dir,
    )
    assert opts['extractor_args'] == {'youtube': {'fetch_pot': ['never']}}


def test_bgutil_rs_reuse_skips_binary_check_and_hits_version_cache(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    monkeypatch.setattr(yt.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(yt.platform, 'machine', lambda: 'x86_64')
    monkeypatch.setattr(yt, '_get_bgutil_plugin_version', lambda: '0.8.1')

    rs_bin = tools_dir / 'bgutil-rs' / 'bgutil-pot'
    rs_bin.parent.mkdir(parents=True, exist_ok=True)
    rs_bin.write_bytes(b'bgutil-rs-v081')

    run_calls = []

    def _spy_run(cmd, **kwargs):
        run_calls.append((cmd, kwargs))
        res = MagicMock()
        res.returncode = 0
        res.stdout = 'bgutil-pot 0.8.1\n'
        return res

    monkeypatch.setattr(yt.subprocess, 'run', _spy_run)

    # Calling _ensure_bgutil_rs_binary repeatedly probes subprocess only once thanks to _binary_version_cache
    p1, dl1 = yt._ensure_bgutil_rs_binary({}, tools_dir=tools_dir)
    p2, dl2 = yt._ensure_bgutil_rs_binary({}, tools_dir=tools_dir)
    assert (dl1, dl2) == (False, False)
    assert p1 == p2 == rs_bin.resolve()
    assert len(run_calls) == 1

    # Reusing alive managed bgutil-rs proc goes directly to /ping without even entering _ensure_bgutil_rs_binary
    monkeypatch.setattr(
        yt,
        '_ensure_bgutil_rs_binary',
        lambda cfg=None, td=None: (_ for _ in ()).throw(AssertionError('should not call _ensure_bgutil_rs_binary on live reuse')),
    )
    live_proc = MagicMock()
    live_proc.pid = 73001
    live_proc.poll.return_value = None
    with yt._managed_procs_lock:
        yt._managed_processes['bgutil-rs'] = (('http://127.0.0.1:4416', '', str(rs_bin.resolve())), live_proc)
    monkeypatch.setattr(yt, '_ping_pot_server', lambda url, timeout=2.0: (True, '0.8.1'))

    for _ in range(3):
        reused = yt.ensure_pot_provider(
            {'youtube_pot_provider': 'bgutil-rs', 'youtube_pot_server_url': 'http://127.0.0.1:4416'},
            tools_dir=tools_dir,
        )
        assert reused.available is True
        assert reused.reused is True
        assert reused.pid == 73001
    assert len(run_calls) <= 1


def test_ensure_bgutil_rs_binary_stops_bgutil_rs_before_atomic_replace(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    monkeypatch.setattr(yt.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(yt.platform, 'machine', lambda: 'x86_64')

    rs_dir = tools_dir / 'bgutil-rs'
    rs_dir.mkdir(parents=True)
    old_rs = rs_dir / 'bgutil-pot'
    old_rs.write_bytes(b'')  # force re-download on invalid cached binary

    rs_zip = _make_zip_bytes({'bgutil-pot': b'new-bgutil-rs'})
    rs_sha = hashlib.sha256(rs_zip).hexdigest()

    class ApiSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {
                'tag_name': 'v0.8.1',
                'assets': [{
                    'name': 'bgutil-pot-linux-x86_64.zip',
                    'browser_download_url': 'https://github.com/x/bgutil-pot-linux-x86_64.zip',
                    'digest': f'sha256:{rs_sha}',
                }],
            }
            return resp

    monkeypatch.setattr(yt, '_build_requests_session', lambda proxy=None: ApiSession())
    monkeypatch.setattr(
        yt,
        '_download_file',
        lambda url, dest, proxy=None, expected_sha256=None, timeout=120: (
            dest.parent.mkdir(parents=True, exist_ok=True),
            dest.write_bytes(rs_zip),
            dest,
        )[2],
    )
    monkeypatch.setattr(yt, '_probe_binary_version', lambda path, args=None: 'bgutil-pot 0.8.1')

    events = []
    rs_proc = MagicMock()
    rs_proc.poll.return_value = None
    rs_proc.terminate.side_effect = lambda: events.append('stop-bgutil-rs')
    deno_proc = MagicMock()
    deno_proc.poll.return_value = None

    with yt._managed_procs_lock:
        yt._managed_processes['bgutil-rs'] = (('http://127.0.0.1:4416', '', str(old_rs)), rs_proc)
        yt._managed_processes['bgutil-deno'] = (('http://127.0.0.1:4417', '', '/usr/bin/deno'), deno_proc)

    real_replace = yt._atomic_replace_dir

    def _spy_replace(src, dst, defer_cleanup=False):
        assert 'bgutil-rs' not in yt._managed_processes
        events.append('atomic-replace')
        return real_replace(src, dst, defer_cleanup=defer_cleanup)

    monkeypatch.setattr(yt, '_atomic_replace_dir', _spy_replace)

    bin_path, downloaded = yt._ensure_bgutil_rs_binary({}, tools_dir=tools_dir)
    assert downloaded is True
    assert events == ['stop-bgutil-rs', 'atomic-replace']
    assert 'bgutil-rs' not in yt._managed_processes
    rs_proc.terminate.assert_called_once()
    deno_proc.terminate.assert_not_called()
    assert bin_path.read_bytes() == b'new-bgutil-rs'


def test_get_youtube_tools_status_marks_runtime_support_and_min_version(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    monkeypatch.setattr(yt, 'get_builtin_yt_dlp_version', lambda tools_dir=None: '2026.12.06')
    monkeypatch.setattr(yt, 'get_builtin_ejs_version', lambda tools_dir=None: '0.9.0')

    bins = {
        'deno': '/usr/local/bin/deno',
        'node': '/usr/bin/node',
        'bun': None,
    }
    vers = {
        '/usr/local/bin/deno': 'deno 2.9.8',
        '/usr/bin/node': 'v20.19.0',
    }
    monkeypatch.setattr(yt, '_find_system_binary', lambda name: bins.get(name))
    monkeypatch.setattr(yt, '_probe_binary_version', lambda path, args=None: vers.get(path, ''))

    status = yt.get_youtube_tools_status({}, tools_dir=tools_dir)
    runtimes = status['detected_system_runtimes']
    assert runtimes['deno']['supported'] is True
    assert runtimes['deno']['min_version'] == yt._format_min_version('deno')
    assert runtimes['node']['supported'] is False
    assert runtimes['node']['min_version'] == yt._format_min_version('node')


def test_bgutil_deno_backoff_bypasses_when_custom_runtime_path_changes(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    monkeypatch.setattr(yt, '_get_bgutil_plugin_version', lambda: '2.0.2')

    bad_deno = tmp_path / 'deno-bad'
    good_deno = tmp_path / 'deno-good'
    bad_deno.write_bytes(b'bad')
    good_deno.write_bytes(b'good')

    monkeypatch.setattr(
        yt,
        '_probe_binary_version',
        lambda path, args=None: 'deno 2.9.8' if Path(path).resolve() == good_deno.resolve() else 'deno 1.0.0',
    )
    server_dir = tools_dir / 'bgutil-deno' / 'server'
    (server_dir / 'src').mkdir(parents=True, exist_ok=True)
    (server_dir / 'src' / 'main.ts').write_text('program.option("--host <HOST>");\n', encoding='utf-8')

    def _fail_ensure_server(deno_path, cfg=None, td=None):
        if Path(deno_path).resolve() == bad_deno.resolve():
            raise RuntimeError('deno-bad failed')
        return server_dir.resolve(), False

    monkeypatch.setattr(yt, '_ensure_bgutil_deno_server_dir', _fail_ensure_server)
    monkeypatch.setattr(yt, '_ping_pot_server', lambda url, timeout=2.0: (False, ''))
    monkeypatch.setattr(yt, '_wait_for_pot_server', lambda url, proc, timeout=20.0: (True, '2.0.2'))

    spawned_cmds = []

    def _fake_popen(cmd, **kwargs):
        spawned_cmds.append(cmd)
        p = MagicMock()
        p.pid = 74000 + len(spawned_cmds)
        p.poll.return_value = None
        return p

    monkeypatch.setattr(yt.subprocess, 'Popen', _fake_popen)

    # First call with deno-bad fails -> enters backoff; identical retry hits backoff
    info1 = yt.ensure_pot_provider(
        {
            'youtube_pot_provider': 'bgutil-deno',
            'youtube_pot_server_url': 'http://127.0.0.1:4416',
            'youtube_js_runtime_path': str(bad_deno),
        },
        tools_dir=tools_dir,
    )
    assert info1.available is False

    info2 = yt.ensure_pot_provider(
        {
            'youtube_pot_provider': 'bgutil-deno',
            'youtube_pot_server_url': 'http://127.0.0.1:4416',
            'youtube_js_runtime_path': str(bad_deno),
        },
        tools_dir=tools_dir,
    )
    assert info2.available is False
    assert '冷却退避' in info2.error

    # Updating youtube_js_runtime_path to deno-good bypasses 300s backoff immediately
    info3 = yt.ensure_pot_provider(
        {
            'youtube_pot_provider': 'bgutil-deno',
            'youtube_pot_server_url': 'http://127.0.0.1:4416',
            'youtube_js_runtime_path': str(good_deno),
        },
        tools_dir=tools_dir,
    )
    assert info3.available is True
    assert info3.started is True
    assert spawned_cmds[0][0] == str(good_deno.resolve())


def test_deferred_swap_and_obsolete_rmtree_run_outside_active_jobs_lock(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    override_dir = tools_dir / 'yt-dlp'
    (override_dir / 'yt_dlp').mkdir(parents=True)
    (override_dir / 'yt_dlp' / '__init__.py').write_text('__version__ = "2026.12.10"\n', encoding='utf-8')
    yt._write_manifest(override_dir / 'manifest.json', {'yt_dlp_version': '2026.12.10', 'yt_dlp_ejs_version': '0.9.0'})

    monkeypatch.setattr(yt, 'get_builtin_yt_dlp_version', lambda tools_dir=None: '2026.12.06')
    monkeypatch.setattr(yt, 'get_builtin_ejs_version', lambda tools_dir=None: '0.9.0')

    real_rmtree = yt.shutil.rmtree
    rmtree_lock_states = []

    def _spy_rmtree(path, *args, **kwargs):
        rmtree_lock_states.append((str(path), yt._active_jobs_lock.locked()))
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(yt.shutil, 'rmtree', _spy_rmtree)

    # 1) Deferred override swap removes old backup directory ONLY after _active_jobs_lock is released
    staging = tools_dir / '.yt-dlp-staging-swap'
    (staging / 'yt_dlp').mkdir(parents=True)
    (staging / 'yt_dlp' / '__init__.py').write_text('__version__ = "2026.12.28"\n', encoding='utf-8')
    yt._write_manifest(staging / 'manifest.json', {'yt_dlp_version': '2026.12.28', 'yt_dlp_ejs_version': '0.9.3'})

    with yt.track_yt_dlp_job():
        yt._pending_override_swap = (staging, override_dir)
    assert '2026.12.28' in (override_dir / 'yt_dlp' / '__init__.py').read_text(encoding='utf-8')
    assert rmtree_lock_states
    assert all(locked is False for _, locked in rmtree_lock_states)
    assert not list(tools_dir.glob('.yt-dlp.bak-*'))

    # 2) Deferred obsolete cleanup renames under lock and executes shutil.rmtree outside _active_jobs_lock
    rmtree_lock_states.clear()
    monkeypatch.setattr(yt, 'get_builtin_yt_dlp_version', lambda tools_dir=None: '2026.12.28')
    monkeypatch.setattr(yt, 'get_builtin_ejs_version', lambda tools_dir=None: '0.9.3')
    with yt.track_yt_dlp_job():
        state = yt.activate_yt_dlp_override(tools_dir)
        assert state['source'] == 'builtin'
        assert yt._pending_obsolete_cleanup == override_dir
    assert not override_dir.exists()
    assert rmtree_lock_states
    assert all(locked is False for _, locked in rmtree_lock_states)
    assert not list(tools_dir.glob('.yt-dlp.obsolete-*'))


def test_reconcile_pot_provider_and_web_configuration_put_stop_managed_procs(tmp_path, monkeypatch):
    exe_name = 'deno.exe' if yt.platform.system() == 'Windows' else 'deno'
    managed_deno = (tmp_path / 'youtube_tools' / 'deno' / exe_name).resolve()

    proc = MagicMock()
    proc.pid = 75001
    proc.poll.return_value = None

    with yt._managed_procs_lock:
        yt._managed_processes['bgutil-deno'] = (
            ('http://127.0.0.1:4416', 'http://127.0.0.1:7890', str(managed_deno)),
            proc,
        )

    download_called = []
    monkeypatch.setattr(yt, '_download_file', lambda *a, **kw: download_called.append(True))
    monkeypatch.setattr(yt, '_ensure_managed_deno', lambda *a, **kw: download_called.append(True))

    # Matching (provider, base_url, proxy, runtime) leaves process untouched
    yt.reconcile_pot_provider_on_config_change({
        'youtube_pot_provider': 'bgutil-deno',
        'youtube_pot_server_url': 'http://127.0.0.1:4416',
        'youtube_tool_proxy': 'http://127.0.0.1:7890',
    })
    proc.terminate.assert_not_called()
    assert 'bgutil-deno' in yt._managed_processes

    # Switching to 'none' immediately stops managed process without triggering downloads
    yt.reconcile_pot_provider_on_config_change({'youtube_pot_provider': 'none'})
    proc.terminate.assert_called_once()
    assert yt._managed_processes == {}
    assert download_called == []

    # Switching proxy on running process also stops it immediately
    proc2 = MagicMock()
    proc2.pid = 75002
    proc2.poll.return_value = None
    with yt._managed_procs_lock:
        yt._managed_processes['bgutil-deno'] = (
            ('http://127.0.0.1:4416', 'http://127.0.0.1:7890', '/usr/bin/deno'),
            proc2,
        )
    yt.reconcile_pot_provider_on_config_change({
        'youtube_pot_provider': 'bgutil-deno',
        'youtube_pot_server_url': 'http://127.0.0.1:4416',
        'youtube_tool_proxy': 'socks5h://127.0.0.1:10808',
    })
    proc2.terminate.assert_called_once()
    assert yt._managed_processes == {}

    # PUT /v1/configuration reconciles running PO Token processes after config.load_from_db
    import biliup.web as biliup_web
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from biliup.database.models import BaseModel

    db_file = tmp_path / 'config_test.sqlite3'
    engine = create_engine(f'sqlite:///{db_file}', connect_args={'check_same_thread': False})
    BaseModel.metadata.create_all(engine)
    TestSession = sessionmaker(bind=engine, autoflush=True, autocommit=False)
    monkeypatch.setattr(biliup_web, 'SessionLocal', TestSession)
    monkeypatch.setattr(biliup_web.config, 'data', dict(biliup_web.config.data))

    proc3 = MagicMock()
    proc3.pid = 75003
    proc3.poll.return_value = None
    with yt._managed_procs_lock:
        yt._managed_processes['bgutil-deno'] = (('http://127.0.0.1:4416', '', '/usr/bin/deno'), proc3)

    async def _run_put_test():
        app = web.Application()
        app.add_routes(biliup_web.routes)
        async with TestClient(TestServer(app)) as cli:
            resp = await cli.put('/v1/configuration', json={'youtube_pot_provider': 'none'})
            assert resp.status == 200

    asyncio.run(_run_put_test())
    engine.dispose()
    proc3.terminate.assert_called_once()
    assert yt._managed_processes == {}


def test_plugins_to_thread_no_preexec_fn_and_main_sigterm_cleanup(tmp_path, monkeypatch):
    import types
    import biliup.__main__ as main_mod
    import biliup.app as app_mod
    import biliup.plugins.general as general_mod
    import biliup.plugins.twitch as twitch_mod
    import biliup.web as web_mod

    # 1) YDownload and TwitchVideos run sync yt-dlp inside worker threads via asyncio.to_thread
    main_tid = threading.get_ident()
    seen_tids = []

    class FakeDownloadError(Exception):
        pass

    class FakeYdl:
        def __init__(self, opts=None):
            self.opts = opts or {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False, process=True):
            seen_tids.append(threading.get_ident())
            if 'twitch' in url:
                if 'unauthorized' in url and len(seen_tids) == 2:
                    raise RuntimeError('401 Unauthorized')
                if not process:
                    return {'entries': [{'url': 'https://twitch.tv/videos/1'}]}
                return {'title': 'vod', 'url': 'https://cdn.example/vod.m3u8', 'thumbnails': [{'url': 'https://thumb'}]}
            return {'formats': [{'format_id': 'best'}]}

        def in_download_archive(self, entry):
            return False

    fake_ydl_mod = types.SimpleNamespace(
        __name__='yt_dlp',
        YoutubeDL=FakeYdl,
        utils=types.SimpleNamespace(DownloadError=FakeDownloadError),
    )
    monkeypatch.setattr(general_mod, '_resolve_yt_dlp', lambda: fake_ydl_mod)
    monkeypatch.setattr(twitch_mod, '_resolve_yt_dlp', lambda: fake_ydl_mod)
    monkeypatch.setitem(twitch_mod.config.data, 'user', {'twitch_cookie': 'stale-test-token'})
    monkeypatch.setattr(twitch_mod.TwitchUtils, '_invalid_auth_token', None)

    y_dl = general_mod.YDownload('y', 'https://example.com/v')
    assert asyncio.run(y_dl.acheck_stream(True)) is True
    tv = twitch_mod.TwitchVideos('t', 'https://twitch.tv/user/videos/unauthorized')
    assert asyncio.run(tv.acheck_stream(False)) is True
    assert tv.room_title == 'vod'
    assert len(seen_tids) >= 3
    assert all(tid != main_tid for tid in seen_tids)

    # 2) ensure_pot_provider on Linux never passes unsafe preexec_fn to subprocess.Popen
    assert not hasattr(yt, '_linux_pdeathsig_preexec')
    monkeypatch.setattr(yt.platform, 'system', lambda: 'Linux')
    tools_dir = tmp_path / 'tools_linux'
    server_dir = tools_dir / 'bgutil-deno' / 'server'
    server_dir.mkdir(parents=True)
    deno_bin = tools_dir / 'deno' / 'deno'
    deno_bin.parent.mkdir(parents=True)
    deno_bin.write_text('deno', encoding='utf-8')
    monkeypatch.setattr(yt, '_get_bgutil_plugin_version', lambda: '2.0.2')
    monkeypatch.setattr(
        yt,
        '_resolve_deno_for_bgutil',
        lambda cfg, td=None: yt.RuntimeInfo(name='deno', path=str(deno_bin), version='2.5.0', source='managed'),
    )
    monkeypatch.setattr(yt, '_ensure_bgutil_deno_server_dir', lambda deno_path, cfg, td=None: (server_dir, False))
    monkeypatch.setattr(yt, '_ping_pot_server', lambda url, timeout=2.0: (False, ''))
    monkeypatch.setattr(yt, '_wait_for_pot_server', lambda url, proc, timeout=20.0: (True, '2.0.2'))

    seen_popen_kwargs = []
    fake_pot_proc = MagicMock()
    fake_pot_proc.pid = 76001
    fake_pot_proc.poll.return_value = None

    def _fake_popen(cmd, **kwargs):
        seen_popen_kwargs.append(dict(kwargs))
        return fake_pot_proc

    monkeypatch.setattr(yt.subprocess, 'Popen', _fake_popen)
    pot_info = yt.ensure_pot_provider({'youtube_pot_provider': 'bgutil-deno'}, tools_dir=tools_dir)
    assert pot_info.available is True
    assert len(seen_popen_kwargs) == 1
    assert 'preexec_fn' not in seen_popen_kwargs[0]
    yt._stop_managed_processes()

    # 3) Non-daemon main() registers SIGTERM handler and invokes runner.cleanup() + _cleanup_managed_processes()
    cleaned_pot = []
    runner_cleaned = []
    monkeypatch.setattr(app_mod, 'event_manager', MagicMock())
    monkeypatch.setattr(yt, 'activate_yt_dlp_override', lambda: None)
    monkeypatch.setattr(yt, '_cleanup_managed_processes', lambda: cleaned_pot.append(True))
    monkeypatch.setattr(main_mod.shutil, 'rmtree', lambda *a, **kw: None)
    monkeypatch.setattr('biliup.engine.download.recover_stale_mesio_tmp', lambda: None)

    fake_runner = MagicMock()

    async def _fake_runner_cleanup():
        runner_cleaned.append(True)

    fake_runner.cleanup = _fake_runner_cleanup

    async def _fake_service(args):
        return fake_runner

    monkeypatch.setattr(web_mod, 'service', _fake_service)

    class DummyDetector:
        def __init__(self, *args, **kwargs):
            self.task = None

        async def astart(self):
            self.task = asyncio.create_task(asyncio.sleep(10))
            await self.task

        def stop(self):
            if self.task is not None:
                self.task.cancel()

    monkeypatch.setattr(main_mod, 'AutoReload', DummyDetector)

    async def _run_main_with_sigterm():
        loop = asyncio.get_running_loop()
        registered_handlers = {}
        monkeypatch.setattr(loop, 'add_signal_handler', lambda sig, cb: registered_handlers.setdefault(sig, cb))
        monkeypatch.setattr(loop, 'remove_signal_handler', lambda sig: registered_handlers.pop(sig, None))
        fake_args = types.SimpleNamespace(no_http=False)
        task = asyncio.create_task(main_mod.main(fake_args))
        await asyncio.sleep(0.05)
        sigterm = getattr(main_mod.signal, 'SIGTERM', None)
        assert sigterm in registered_handlers
        registered_handlers[sigterm]()
        await task

    asyncio.run(_run_main_with_sigterm())
    assert runner_cleaned == [True]
    assert cleaned_pot == [True]
    if 'biliup.handler' in sys.modules:
        sys.modules['biliup.handler'].reset_upload_shutdown()


def test_atomic_replace_dir_and_stage_dir_fail_fast_without_shutil_fallback(tmp_path, monkeypatch):
    real_rename = yt.os.rename

    # 1) First os.rename raises PermissionError -> fails immediately without shutil.copytree/rmtree; target intact, no backup
    target1 = tmp_path / 'target1'
    target1.mkdir()
    (target1 / 'keep.txt').write_text('original-1', encoding='utf-8')
    staging1 = tmp_path / 'staging1'
    staging1.mkdir()
    (staging1 / 'new.txt').write_text('new-1', encoding='utf-8')

    copytree_calls = []
    rmtree_calls = []
    monkeypatch.setattr(yt.shutil, 'copytree', lambda *a, **kw: copytree_calls.append(a))
    monkeypatch.setattr(yt.shutil, 'rmtree', lambda *a, **kw: rmtree_calls.append(a))
    monkeypatch.setattr(yt.os, 'rename', lambda src, dst: (_ for _ in ()).throw(PermissionError('locked file')))

    with pytest.raises(PermissionError, match='locked file'):
        yt._atomic_replace_dir(staging1, target1)
    assert copytree_calls == []
    assert rmtree_calls == []
    assert (target1 / 'keep.txt').read_text(encoding='utf-8') == 'original-1'
    assert not list(tmp_path.glob('.target1.bak-*'))

    # 2) Second rename (staging -> target) and rollback rename (backup -> target) both fail:
    # backup_dir must stay preserved for BOTH defer_cleanup=False and defer_cleanup=True
    for idx, defer_cleanup in enumerate((False, True)):
        tgt = tmp_path / f'target_double_fail_{idx}'
        tgt.mkdir()
        (tgt / 'old.txt').write_text(f'old-{idx}', encoding='utf-8')
        stg = tmp_path / f'staging_double_fail_{idx}'
        stg.mkdir()
        (stg / 'new.txt').write_text(f'new-{idx}', encoding='utf-8')

        rename_count = {'n': 0}

        def _double_fail_rename(src, dst, _cnt=rename_count):
            _cnt['n'] += 1
            if _cnt['n'] == 1:
                return real_rename(src, dst)
            if _cnt['n'] == 2:
                raise PermissionError('swap failed')
            raise PermissionError('rollback failed')

        monkeypatch.setattr(yt.os, 'rename', _double_fail_rename)
        with pytest.raises(PermissionError, match='swap failed'):
            yt._atomic_replace_dir(stg, tgt, defer_cleanup=defer_cleanup)
        monkeypatch.setattr(yt.os, 'rename', real_rename)

        backups = list(tmp_path.glob(f'.target_double_fail_{idx}.bak-*'))
        assert len(backups) == 1
        assert (backups[0] / 'old.txt').read_text(encoding='utf-8') == f'old-{idx}'
        assert rmtree_calls == []
        assert copytree_calls == []

    # 3) _stage_dir_for_removal raises PermissionError immediately without shutil.copytree/rmtree
    target_stage = tmp_path / 'obsolete_dir'
    target_stage.mkdir()
    (target_stage / 'stay.txt').write_text('stay', encoding='utf-8')
    monkeypatch.setattr(yt.os, 'rename', lambda src, dst: (_ for _ in ()).throw(PermissionError('busy')))
    with pytest.raises(PermissionError, match='busy'):
        yt._stage_dir_for_removal(target_stage, 'obsolete')
    assert copytree_calls == []
    assert rmtree_calls == []
    assert (target_stage / 'stay.txt').read_text(encoding='utf-8') == 'stay'
    assert not list(tmp_path.glob('.obsolete_dir.obsolete-*'))


def test_reconcile_pot_provider_detects_custom_deno_changes_and_clear(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    custom_a = tmp_path / 'custom_a' / ('deno.exe' if yt.platform.system() == 'Windows' else 'deno')
    custom_b = tmp_path / 'custom_b' / ('deno.exe' if yt.platform.system() == 'Windows' else 'deno')
    sys_deno = tmp_path / 'sys_bin' / ('deno.exe' if yt.platform.system() == 'Windows' else 'deno')
    for p in (custom_a, custom_b, sys_deno):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('deno', encoding='utf-8')

    monkeypatch.setattr(yt, '_find_system_binary', lambda name: str(sys_deno) if name == 'deno' else None)
    monkeypatch.setattr(yt, '_download_file', lambda *a, **kw: (_ for _ in ()).throw(AssertionError('no download')))
    monkeypatch.setattr(yt.subprocess, 'Popen', lambda *a, **kw: (_ for _ in ()).throw(AssertionError('no spawn')))
    monkeypatch.setattr(yt.subprocess, 'run', lambda *a, **kw: (_ for _ in ()).throw(AssertionError('no probe')))

    # Case 1: Custom deno A unchanged -> keep running
    proc1 = MagicMock()
    proc1.pid = 77001
    proc1.poll.return_value = None
    with yt._managed_procs_lock:
        yt._managed_processes['bgutil-deno'] = (('http://127.0.0.1:4416', '', str(custom_a.resolve())), proc1)

    yt.reconcile_pot_provider_on_config_change(
        {'youtube_pot_provider': 'bgutil-deno', 'youtube_js_runtime_path': str(custom_a)},
        tools_dir=tools_dir,
    )
    proc1.terminate.assert_not_called()
    assert 'bgutil-deno' in yt._managed_processes

    # Case 2: Switching custom deno A -> custom deno B immediately stops proc1
    yt.reconcile_pot_provider_on_config_change(
        {'youtube_pot_provider': 'bgutil-deno', 'youtube_js_runtime_path': str(custom_b)},
        tools_dir=tools_dir,
    )
    proc1.terminate.assert_called_once()
    assert yt._managed_processes == {}

    # Case 3: Clearing custom deno path stops old custom-deno process
    proc2 = MagicMock()
    proc2.pid = 77002
    proc2.poll.return_value = None
    with yt._managed_procs_lock:
        yt._managed_processes['bgutil-deno'] = (('http://127.0.0.1:4416', '', str(custom_a.resolve())), proc2)

    yt.reconcile_pot_provider_on_config_change(
        {'youtube_pot_provider': 'bgutil-deno', 'youtube_js_runtime_path': ''},
        tools_dir=tools_dir,
    )
    proc2.terminate.assert_called_once()
    assert yt._managed_processes == {}

    # Case 4: Setting custom deno when system deno was running also stops system-deno process
    proc3 = MagicMock()
    proc3.pid = 77003
    proc3.poll.return_value = None
    with yt._managed_procs_lock:
        yt._managed_processes['bgutil-deno'] = (('http://127.0.0.1:4416', '', str(sys_deno.resolve())), proc3)

    yt.reconcile_pot_provider_on_config_change(
        {'youtube_pot_provider': 'bgutil-deno', 'youtube_js_runtime_path': str(custom_a)},
        tools_dir=tools_dir,
    )
    proc3.terminate.assert_called_once()
    assert yt._managed_processes == {}


def test_ensure_pot_provider_aborts_on_concurrent_reconcile_without_backoff(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    server_dir = tools_dir / 'bgutil-deno' / 'server'
    server_dir.mkdir(parents=True)
    deno_bin = tools_dir / 'deno' / ('deno.exe' if yt.platform.system() == 'Windows' else 'deno')
    deno_bin.parent.mkdir(parents=True)
    deno_bin.write_text('deno', encoding='utf-8')

    monkeypatch.setattr(yt, '_get_bgutil_plugin_version', lambda: '2.0.2')
    monkeypatch.setattr(
        yt,
        '_resolve_deno_for_bgutil',
        lambda cfg, td=None: yt.RuntimeInfo(name='deno', path=str(deno_bin.resolve()), version='2.5.0', source='managed'),
    )
    monkeypatch.setattr(yt, '_ping_pot_server', lambda url, timeout=2.0: (False, ''))

    # Scenario 1: Reconcile fires during download/install while _managed_processes is still empty
    in_download = threading.Event()
    resume_download = threading.Event()
    popen_calls = []

    def _slow_server_dir(deno_path, cfg, td=None):
        in_download.set()
        assert resume_download.wait(timeout=3.0)
        return server_dir, True

    monkeypatch.setattr(yt, '_ensure_bgutil_deno_server_dir', _slow_server_dir)
    monkeypatch.setattr(
        yt.subprocess,
        'Popen',
        lambda cmd, **kw: popen_calls.append(cmd) or MagicMock(),
    )

    results = []

    def _run_ensure():
        results.append(
            yt.ensure_pot_provider(
                {'youtube_pot_provider': 'bgutil-deno', 'youtube_pot_server_url': 'http://127.0.0.1:4416'},
                tools_dir=tools_dir,
            )
        )

    th = threading.Thread(target=_run_ensure)
    th.start()
    assert in_download.wait(timeout=3.0)
    assert yt._managed_processes == {}
    yt.reconcile_pot_provider_on_config_change({'youtube_pot_provider': 'none'}, tools_dir=tools_dir)
    resume_download.set()
    th.join(timeout=3.0)

    assert len(results) == 1
    assert results[0].available is False
    assert popen_calls == []
    assert yt._managed_processes == {}
    assert yt._pot_init_backoff is None

    # Scenario 2: Reconcile fires during _wait_for_pot_server readiness wait -> terminates proc & leaves no backoff
    monkeypatch.setattr(yt, '_ensure_bgutil_deno_server_dir', lambda deno_path, cfg, td=None: (server_dir, False))
    wait_proc = MagicMock()
    wait_proc.pid = 78001
    wait_proc.poll.return_value = None
    in_wait = threading.Event()
    resume_wait = threading.Event()

    def _blocking_wait(url, proc, timeout=20.0):
        in_wait.set()
        assert resume_wait.wait(timeout=3.0)
        return False, ''

    monkeypatch.setattr(yt.subprocess, 'Popen', lambda cmd, **kw: wait_proc)
    monkeypatch.setattr(yt, '_wait_for_pot_server', _blocking_wait)

    wait_results = []
    th2 = threading.Thread(
        target=lambda: wait_results.append(
            yt.ensure_pot_provider(
                {'youtube_pot_provider': 'bgutil-deno', 'youtube_pot_server_url': 'http://127.0.0.1:4416'},
                tools_dir=tools_dir,
            )
        )
    )
    th2.start()
    assert in_wait.wait(timeout=3.0)
    yt.reconcile_pot_provider_on_config_change({'youtube_pot_provider': 'none'}, tools_dir=tools_dir)
    resume_wait.set()
    th2.join(timeout=3.0)

    assert len(wait_results) == 1
    assert wait_results[0].available is False
    wait_proc.terminate.assert_called()
    assert yt._managed_processes == {}
    assert yt._pot_init_backoff is None

    # Scenario 3: Reconcile fires right inside subprocess.Popen before _managed_processes registration
    post_popen_proc = MagicMock()
    post_popen_proc.pid = 78002
    post_popen_proc.poll.return_value = None

    def _popen_raced(cmd, **kw):
        yt.reconcile_pot_provider_on_config_change({'youtube_pot_provider': 'none'}, tools_dir=tools_dir)
        return post_popen_proc

    monkeypatch.setattr(yt.subprocess, 'Popen', _popen_raced)
    raced_info = yt.ensure_pot_provider(
        {'youtube_pot_provider': 'bgutil-deno', 'youtube_pot_server_url': 'http://127.0.0.1:4416'},
        tools_dir=tools_dir,
    )
    assert raced_info.available is False
    post_popen_proc.terminate.assert_called_once()
    assert yt._managed_processes == {}
    assert yt._pot_init_backoff is None

    # Scenario 4: Reconcile fires during wait even if _wait_for_pot_server returned ready=True concurrently
    wait_ready_proc = MagicMock()
    wait_ready_proc.pid = 78003
    wait_ready_proc.poll.return_value = None
    monkeypatch.setattr(yt.subprocess, 'Popen', lambda cmd, **kw: wait_ready_proc)

    def _wait_ready_raced(url, proc, timeout=20.0):
        yt.reconcile_pot_provider_on_config_change({'youtube_pot_provider': 'none'}, tools_dir=tools_dir)
        return True, '2.0.2'

    monkeypatch.setattr(yt, '_wait_for_pot_server', _wait_ready_raced)
    wait_ready_info = yt.ensure_pot_provider(
        {'youtube_pot_provider': 'bgutil-deno', 'youtube_pot_server_url': 'http://127.0.0.1:4416'},
        tools_dir=tools_dir,
    )
    assert wait_ready_info.available is False
    wait_ready_proc.terminate.assert_called()
    assert yt._managed_processes == {}
    assert yt._pot_init_backoff is None

    # Scenario 5: Saving unrelated config with identical PO Token settings does NOT advance epoch or abort startup
    unrelated_proc = MagicMock()
    unrelated_proc.pid = 78004
    unrelated_proc.poll.return_value = None
    in_unrelated_dl = threading.Event()
    resume_unrelated_dl = threading.Event()

    def _slow_dl_unrelated(deno_path, cfg, td=None):
        in_unrelated_dl.set()
        assert resume_unrelated_dl.wait(timeout=3.0)
        return server_dir, True

    monkeypatch.setattr(yt, '_ensure_bgutil_deno_server_dir', _slow_dl_unrelated)
    monkeypatch.setattr(yt.subprocess, 'Popen', lambda cmd, **kw: unrelated_proc)
    monkeypatch.setattr(yt, '_wait_for_pot_server', lambda url, proc, timeout=20.0: (True, '2.0.2'))

    unrelated_results = []
    th3 = threading.Thread(
        target=lambda: unrelated_results.append(
            yt.ensure_pot_provider(
                {'youtube_pot_provider': 'bgutil-deno', 'youtube_pot_server_url': 'http://127.0.0.1:4416'},
                tools_dir=tools_dir,
            )
        )
    )
    th3.start()
    assert in_unrelated_dl.wait(timeout=3.0)
    epoch_before = yt._pot_config_epoch
    yt.reconcile_pot_provider_on_config_change(
        {
            'youtube_pot_provider': 'bgutil-deno',
            'youtube_pot_server_url': 'http://127.0.0.1:4416',
            'threads': 4,
        },
        tools_dir=tools_dir,
    )
    assert yt._pot_config_epoch == epoch_before
    resume_unrelated_dl.set()
    th3.join(timeout=3.0)

    assert len(unrelated_results) == 1
    assert unrelated_results[0].available is True
    assert unrelated_results[0].pid == 78004
    assert yt._in_flight_pot_configs == {}
    yt._stop_managed_processes()

    # Scenario 6: Reconcile fires during preflight (before _pot_provider_lock and before in_flight_sig) -> epoch advances & aborts
    in_preflight = threading.Event()
    resume_preflight = threading.Event()
    preflight_popen_calls = []

    def _slow_plugin_ver():
        in_preflight.set()
        assert resume_preflight.wait(timeout=3.0)
        return '2.0.2'

    monkeypatch.setattr(yt, '_get_bgutil_plugin_version', _slow_plugin_ver)
    deno_resolve_calls = []
    monkeypatch.setattr(
        yt,
        '_resolve_deno_for_bgutil',
        lambda cfg, td=None: (
            deno_resolve_calls.append(cfg),
            yt.RuntimeInfo(name='deno', path=str(deno_bin.resolve()), version='2.5.0', source='managed'),
        )[1],
    )
    monkeypatch.setattr(
        yt.subprocess,
        'Popen',
        lambda cmd, **kw: preflight_popen_calls.append(cmd) or MagicMock(),
    )

    preflight_results = []
    th4 = threading.Thread(
        target=lambda: preflight_results.append(
            yt.ensure_pot_provider(
                {'youtube_pot_provider': 'bgutil-deno', 'youtube_pot_server_url': 'http://127.0.0.1:4416'},
                tools_dir=tools_dir,
            )
        )
    )
    th4.start()
    assert in_preflight.wait(timeout=3.0)
    assert yt._managed_processes == {}
    assert yt._in_flight_pot_configs != {}
    epoch_before_preflight = yt._pot_config_epoch
    yt.reconcile_pot_provider_on_config_change({'youtube_pot_provider': 'none'}, tools_dir=tools_dir)
    assert yt._pot_config_epoch == epoch_before_preflight + 1
    resume_preflight.set()
    th4.join(timeout=3.0)

    assert len(preflight_results) == 1
    assert preflight_results[0].available is False
    assert '已取消' in preflight_results[0].error
    assert deno_resolve_calls == []
    assert preflight_popen_calls == []
    assert yt._managed_processes == {}
    assert yt._in_flight_pot_configs == {}
    assert yt._pot_init_backoff is None

    # Scenario 7: Thread queued on _pot_provider_lock sees pre-acquired reconcile epoch increment and aborts immediately
    monkeypatch.setattr(yt, '_get_bgutil_plugin_version', lambda: '2.0.2')
    locked_results = []
    in_lock_wait = threading.Event()
    with yt._pot_provider_lock:
        th5 = threading.Thread(
            target=lambda: (
                in_lock_wait.set(),
                locked_results.append(
                    yt.ensure_pot_provider(
                        {'youtube_pot_provider': 'bgutil-deno', 'youtube_pot_server_url': 'http://127.0.0.1:4416'},
                        tools_dir=tools_dir,
                    )
                ),
            )
        )
        th5.start()
        assert in_lock_wait.wait(timeout=3.0)
        # Wait deterministically until th5 finishes preflight and writes its confirmed signature before acquiring _pot_provider_lock
        deadline = yt.time.monotonic() + 3.0
        while not any(isinstance(v, tuple) for v in yt._in_flight_pot_configs.values()):
            assert yt.time.monotonic() < deadline
            yt.time.sleep(0.005)
        yt.reconcile_pot_provider_on_config_change({'youtube_pot_provider': 'none'}, tools_dir=tools_dir)
    th5.join(timeout=3.0)

    assert len(locked_results) == 1
    assert locked_results[0].available is False
    assert '已取消' in locked_results[0].error
    assert deno_resolve_calls == []
    assert preflight_popen_calls == []
    assert yt._managed_processes == {}
    assert yt._in_flight_pot_configs == {}
    assert yt._pot_init_backoff is None


@pytest.mark.parametrize('failure', ['insecure-wheel', 'missing-digest', 'checksum-mismatch'])
def test_update_rejects_invalid_companion_wheel_without_disturbing_installed_override(
    tmp_path, monkeypatch, failure
):
    tools_dir = tmp_path / 'youtube_tools'
    override = tools_dir / 'yt-dlp'
    installed = override / 'yt_dlp' / '__init__.py'
    installed.parent.mkdir(parents=True)
    installed.write_text('INSTALLED = True\n', encoding='utf-8')
    manifest = {'yt_dlp_version': '2026.12.10', 'yt_dlp_ejs_version': '0.9.0'}
    (override / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    monkeypatch.setattr(yt, 'get_builtin_yt_dlp_version', lambda tools_dir=None: '2026.12.6')
    monkeypatch.setattr(yt, 'get_builtin_ejs_version', lambda tools_dir=None: '0.9.0')

    def wheel(name, contents):
        return {
            'filename': f'{name}-py3-none-any.whl',
            'packagetype': 'bdist_wheel',
            'url': f'https://files.example.test/{name}.whl',
            'digests': {'sha256': hashlib.sha256(contents).hexdigest()},
        }

    yt_bytes = _make_zip_bytes({'yt_dlp/__init__.py': b'INSTALLED = False\n'})
    ejs_bytes = _make_zip_bytes({'yt_dlp_ejs/__init__.py': b''})
    yt_wheel = wheel('yt_dlp', yt_bytes)
    ejs_wheel = wheel('yt_dlp_ejs', ejs_bytes)
    if failure == 'insecure-wheel':
        ejs_wheel['url'] = ejs_wheel['url'].replace('https:', 'http:')
        expected_error, message = RuntimeError, 'HTTPS'
    elif failure == 'missing-digest':
        del ejs_wheel['digests']
        expected_error, message = RuntimeError, 'SHA256'
    else:
        expected_error, message = ValueError, 'SHA256'

    ejs_metadata_url = yt.PYPI_EJS_URL_TEMPLATE.format(version='0.9.1')
    metadata = {
        yt.PYPI_YT_DLP_URL: {
            'info': {'version': '2026.12.20', 'requires_dist': ['yt-dlp-ejs==0.9.1; extra == "default"']},
            'urls': [yt_wheel],
        },
        ejs_metadata_url: {'info': {'version': '0.9.1'}, 'urls': [ejs_wheel]},
    }
    downloads = {
        yt_wheel['url']: yt_bytes,
        ejs_wheel['url']: ejs_bytes + b'corrupt',
    }
    fetched_wheels = []

    def get(url, *, stream=False, **kwargs):
        response = MagicMock()
        if stream:
            fetched_wheels.append(url)
            payload = downloads[url]
            response.__enter__.return_value = response
            response.iter_content.return_value = iter([payload[:10], b'', payload[10:]])
        else:
            response.json.return_value = metadata[url]
        return response

    session = MagicMock()
    session.__enter__.return_value.get.side_effect = get
    monkeypatch.setattr(yt, '_build_requests_session', lambda proxy: session)

    with pytest.raises(expected_error, match=message):
        yt.update_yt_dlp({}, tools_dir=tools_dir)

    if failure == 'checksum-mismatch':
        assert fetched_wheels == [yt_wheel['url'], ejs_wheel['url']]
    else:
        assert fetched_wheels == []
    assert installed.read_text(encoding='utf-8') == 'INSTALLED = True\n'
    assert yt.get_override_yt_dlp_info(tools_dir) == manifest
    assert set(tools_dir.iterdir()) == {override}


@pytest.mark.parametrize('candidate', ['outside', 'incomplete', 'same-version'])
def test_restart_discards_invalid_or_stale_staged_update(tmp_path, monkeypatch, candidate):
    tools_dir = tmp_path / 'youtube_tools'
    override = tools_dir / 'yt-dlp'
    override.mkdir(parents=True)
    monkeypatch.setattr(yt, 'get_builtin_yt_dlp_version', lambda tools_dir=None: '2026.12.10')
    monkeypatch.setattr(yt, 'get_builtin_ejs_version', lambda tools_dir=None: '0.9.0')

    staging = (tmp_path if candidate == 'outside' else tools_dir) / '.yt-dlp-staging-test'
    staging.mkdir()
    version = '2026.12.10' if candidate == 'same-version' else '2026.12.20'
    if candidate != 'incomplete':
        package = staging / 'yt_dlp'
        package.mkdir()
        (package / '__init__.py').touch()
    (staging / 'manifest.json').write_text(json.dumps({'yt_dlp_version': version}), encoding='utf-8')
    marker = yt._get_pending_update_marker_path(override)
    marker.write_text(
        json.dumps({'staging_dir': os.path.relpath(staging, tools_dir), 'yt_dlp_version': version}),
        encoding='utf-8',
    )

    result = yt.activate_yt_dlp_override(tools_dir)

    assert result['source'] == 'builtin'
    assert result['current_version'] == '2026.12.10'
    assert not marker.exists()
    assert staging.exists() == (candidate == 'outside')
    assert not (override / 'yt_dlp').exists()


@pytest.mark.parametrize('plugin', ['general', 'twitch', 'youtube'])
def test_plugins_switch_to_latest_yt_dlp_and_track_public_operations(monkeypatch, plugin):
    from importlib import import_module
    from types import ModuleType, SimpleNamespace

    plugin_mod = import_module(f'biliup.plugins.{plugin}')
    old = ModuleType('yt_dlp')
    old.YoutubeDL = MagicMock(side_effect=AssertionError('stale yt-dlp was used'))
    latest = ModuleType('yt_dlp')
    latest.utils = SimpleNamespace(DownloadError=type('DownloadError', (Exception,), {}))
    latest.YoutubeDL = MagicMock()
    downloader = latest.YoutubeDL.return_value.__enter__.return_value
    monkeypatch.setattr(plugin_mod, 'yt_dlp', old)
    monkeypatch.setattr(plugin_mod, 'get_yt_dlp', lambda: latest)

    active_during_call = []

    def while_tracked(*args, **kwargs):
        active_during_call.append(yt.has_active_yt_dlp_jobs())
        if plugin == 'general':
            raise latest.utils.DownloadError('offline')
        if plugin == 'youtube':
            return {'live_status': 'not_live'}

    url = 'https://example.test/stream'
    if plugin == 'twitch':
        stream = plugin_mod.TwitchVideos('test', url)
        stream.twitch_download_entry = {'id': '123'}
        downloader.record_download_archive.side_effect = while_tracked
        stream.download_success_callback()
        downloader.record_download_archive.assert_called_once_with({'id': '123'})
        latest.YoutubeDL.assert_called_once_with({'download_archive': 'archive.txt'})
    else:
        if plugin == 'general':
            stream = plugin_mod.YDownload('test', url)
        else:
            stream = plugin_mod.YoutubeLive('test', url)
            monkeypatch.setattr(
                plugin_mod, 'build_youtube_ydl_opts',
                lambda opts, *, cfg, for_download: {**opts, 'js_runtimes': {'node': {}}},
            )
        downloader.extract_info.side_effect = while_tracked
        assert asyncio.run(stream.acheck_stream()) is False
        downloader.extract_info.assert_called_once_with(url, download=False)
        if plugin == 'youtube':
            assert latest.YoutubeDL.call_args.args[0]['js_runtimes'] == {'node': {}}

    old.YoutubeDL.assert_not_called()
    assert active_during_call == [True]
    assert not yt.has_active_yt_dlp_jobs()


@pytest.mark.parametrize('sigterm', [True, False], ids=['sigterm', 'external-cancellation'])
def test_main_cleans_up_if_cancelled_during_web_startup(tmp_path, monkeypatch, sigterm):
    from types import SimpleNamespace

    import biliup.__main__ as main_mod
    import biliup.app as app_mod
    import biliup.web as web_mod

    monkeypatch.chdir(tmp_path)
    event_manager = MagicMock()
    cleanup = MagicMock()
    detector = MagicMock()
    monkeypatch.setattr(app_mod, 'event_manager', event_manager)
    monkeypatch.setattr(main_mod, 'AutoReload', detector)
    monkeypatch.setattr(yt, 'activate_yt_dlp_override', MagicMock())
    monkeypatch.setattr(yt, '_cleanup_managed_processes', cleanup)
    monkeypatch.setattr('biliup.engine.download.recover_stale_mesio_tmp', MagicMock())

    async def run():
        loop = asyncio.get_running_loop()
        register = MagicMock()
        remove = MagicMock()
        monkeypatch.setattr(loop, 'add_signal_handler', register)
        monkeypatch.setattr(loop, 'remove_signal_handler', remove)

        async def start_web(args):
            register.assert_called_once()
            if sigterm:
                handler = register.call_args.args[1]
                handler()
                handler()
            else:
                asyncio.current_task().cancel()
            await asyncio.sleep(0)

        monkeypatch.setattr(web_mod, 'service', start_web)
        args = SimpleNamespace(no_http=False)
        if sigterm:
            await main_mod.main(args)
        else:
            with pytest.raises(asyncio.CancelledError):
                await main_mod.main(args)
        remove.assert_called_once_with(main_mod.signal.SIGTERM)

    asyncio.run(run())
    event_manager.start.assert_called_once_with()
    event_manager.stop.assert_called_once_with(wait=False)
    cleanup.assert_called_once_with()
    detector.assert_not_called()
    if 'biliup.handler' in sys.modules:
        sys.modules['biliup.handler'].reset_upload_shutdown()


@pytest.mark.parametrize('operation', ['check', 'update'])
@pytest.mark.parametrize('proxy_override', [None, ' socks5h://127.0.0.1:1080 '], ids=['use-saved', 'override'])
def test_web_youtube_update_proxy_is_request_local(monkeypatch, operation, proxy_override):
    from aiohttp.test_utils import make_mocked_request
    import biliup.web as web_mod

    saved_proxy = 'http://127.0.0.1:9999'
    monkeypatch.setitem(web_mod.config.data, 'youtube_tool_proxy', saved_proxy)
    call = MagicMock(return_value={'ok': True})
    if operation == 'check':
        path = '/v1/youtube/yt-dlp/check-update'
        handler = web_mod.youtube_check_yt_dlp_update
        monkeypatch.setattr(yt, 'check_yt_dlp_update', call)
    else:
        path = '/v1/youtube/yt-dlp/update'
        handler = web_mod.youtube_update_yt_dlp
        monkeypatch.setattr(yt, 'update_yt_dlp', call)

    async def run():
        req = make_mocked_request('POST', path)

        async def request_json():
            return {} if proxy_override is None else {'proxy': proxy_override}

        req.json = request_json
        response = await handler(req)
        assert response.status == 200
        assert json.loads(response.text) == {'ok': True}

    asyncio.run(run())
    call.assert_called_once()
    effective_cfg = call.call_args.args[0]
    assert effective_cfg['youtube_tool_proxy'] == (proxy_override.strip() if proxy_override else saved_proxy)
    assert web_mod.config.data['youtube_tool_proxy'] == saved_proxy


def test_main_sigterm_does_not_hang_on_blocked_event_manager_workers(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    import biliup.__main__ as main_mod
    import biliup.app as app_mod
    import biliup.web as web_mod
    from biliup.engine.event import EventManager

    monkeypatch.chdir(tmp_path)
    pool1 = ThreadPoolExecutor(max_workers=1, thread_name_prefix='test_async1')
    em = EventManager(context={}, pool={'Asynchronous1': pool1})
    worker_started = threading.Event()
    release_worker = threading.Event()
    blocked_future = pool1.submit(lambda: (worker_started.set(), release_worker.wait(timeout=5.0)))
    queued_future = pool1.submit(lambda: None)
    assert worker_started.wait(timeout=3.0)

    runner_cleaned = []
    cleaned_pot = []
    fake_runner = MagicMock()

    async def _fake_runner_cleanup():
        runner_cleaned.append(True)

    fake_runner.cleanup = _fake_runner_cleanup

    async def _fake_service(args):
        return fake_runner

    class DummyDetector:
        def __init__(self, *args, **kwargs):
            self.task = None

        async def astart(self):
            self.task = asyncio.create_task(asyncio.sleep(10))
            await self.task

        def stop(self):
            if self.task is not None:
                self.task.cancel()

    monkeypatch.setattr(app_mod, 'event_manager', em)
    monkeypatch.setattr(web_mod, 'service', _fake_service)
    monkeypatch.setattr(main_mod, 'AutoReload', DummyDetector)
    monkeypatch.setattr(yt, 'activate_yt_dlp_override', lambda: None)
    monkeypatch.setattr(yt, '_cleanup_managed_processes', lambda: cleaned_pot.append(True))
    monkeypatch.setattr(main_mod.shutil, 'rmtree', lambda *a, **kw: None)
    monkeypatch.setattr('biliup.engine.download.recover_stale_mesio_tmp', lambda: None)

    try:
        async def _run():
            detector_started = asyncio.Event()

            class SignaledDetector(DummyDetector):
                async def astart(self):
                    self.task = asyncio.create_task(asyncio.sleep(10))
                    detector_started.set()
                    await self.task

            monkeypatch.setattr(main_mod, 'AutoReload', SignaledDetector)
            loop = asyncio.get_running_loop()
            registered = {}
            monkeypatch.setattr(loop, 'add_signal_handler', lambda sig, cb: registered.setdefault(sig, cb))
            monkeypatch.setattr(loop, 'remove_signal_handler', lambda sig: registered.pop(sig, None))

            task = asyncio.create_task(main_mod.main(SimpleNamespace(no_http=False)))
            await asyncio.wait_for(detector_started.wait(), timeout=2.0)
            sigterm = main_mod.signal.SIGTERM
            assert sigterm in registered
            # Trigger SIGTERM while worker thread is still blocked; cleanup must not stall
            registered[sigterm]()
            await asyncio.wait_for(task, timeout=2.0)

        asyncio.run(_run())
        assert not release_worker.is_set()
        assert runner_cleaned == [True]
        assert cleaned_pot == [True]
        assert queued_future.cancelled() is True
    finally:
        release_worker.set()
        blocked_future.result(timeout=3.0)
        if 'biliup.handler' in sys.modules:
            sys.modules['biliup.handler'].reset_upload_shutdown()

    # EventManager.stop(wait=...) also falls back cleanly if a custom pool rejects cancel_futures
    legacy_calls = []

    class LegacyPool:
        def shutdown(self, wait=True):
            legacy_calls.append(wait)

    em_legacy = EventManager(context={}, pool={'legacy': LegacyPool()})
    em_legacy.stop()
    em_legacy.stop(wait=False)
    assert legacy_calls == [True, False]


@pytest.mark.parametrize(
    'exc_factory',
    [asyncio.CancelledError, lambda: OSError(98, 'Address already in use')],
    ids=['cancelled', 'port-in-use'],
)
def test_web_service_cleans_up_runner_when_site_start_fails(monkeypatch, exc_factory):
    from types import SimpleNamespace

    import biliup.web as web_mod

    created_runners = []
    cleanup_calls = []

    class SpyAppRunner(web_mod.web.AppRunner):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created_runners.append(self)

        async def cleanup(self):
            cleanup_calls.append(self)
            return await super().cleanup()

    log_startup_mock = MagicMock()
    monkeypatch.setattr(web_mod.web, 'AppRunner', SpyAppRunner)
    monkeypatch.setattr(web_mod, 'log_startup', log_startup_mock)

    class FailingSite:
        def __init__(self, runner, host=None, port=None):
            self.runner = runner

        async def start(self):
            raise exc_factory()

    monkeypatch.setattr(web_mod.web, 'TCPSite', FailingSite)

    async def _run():
        args = SimpleNamespace(no_access_log=True, password=None, static_dir=None, host='127.0.0.1', port=19159)
        await web_mod.service(args)

    expected_exc = type(exc_factory())
    with pytest.raises(expected_exc):
        asyncio.run(_run())

    assert len(created_runners) == 1
    assert cleanup_calls == [created_runners[0]]
    log_startup_mock.assert_not_called()


def test_reconcile_pot_provider_ignores_out_of_order_stale_revision(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    tools_dir.mkdir()
    deno_exe = 'deno.exe' if yt.platform.system() == 'Windows' else 'deno'
    expected_deno = str((tools_dir / 'deno' / deno_exe).resolve())
    running_proc = MagicMock()
    running_proc.pid = 81001
    running_proc.poll.return_value = None

    with yt._managed_procs_lock:
        yt._managed_processes['bgutil-deno'] = (
            ('http://127.0.0.1:4416', '', expected_deno),
            running_proc,
        )

    real_inspect = yt._inspect_managed_pot_config
    stale_inspecting = threading.Event()
    resume_stale = threading.Event()
    inspect_calls = []

    def _raced_inspect(cfg, td=None):
        provider = (cfg or {}).get('youtube_pot_provider')
        inspect_calls.append(provider)
        if provider == 'none':
            stale_inspecting.set()
            assert resume_stale.wait(timeout=3.0)
        return real_inspect(cfg, td)

    monkeypatch.setattr(yt, '_inspect_managed_pot_config', _raced_inspect)

    # Stale rev=1 ('none') enters slow inspection; newer rev=2 ('bgutil-deno') overtakes on lock
    t_stale = threading.Thread(
        target=lambda: yt.reconcile_pot_provider_on_config_change(
            {'youtube_pot_provider': 'none'},
            tools_dir=tools_dir,
            rev=1,
        )
    )
    t_stale.start()
    assert stale_inspecting.wait(timeout=3.0)

    yt.reconcile_pot_provider_on_config_change(
        {'youtube_pot_provider': 'bgutil-deno', 'youtube_pot_server_url': 'http://127.0.0.1:4416'},
        tools_dir=tools_dir,
        rev=2,
    )
    assert yt._last_pot_reconcile_rev == 2
    epoch_after_rev2 = yt._pot_config_epoch

    resume_stale.set()
    t_stale.join(timeout=3.0)

    running_proc.terminate.assert_not_called()
    assert 'bgutil-deno' in yt._managed_processes
    assert yt._pot_config_epoch == epoch_after_rev2
    assert yt._last_pot_reconcile_rev == 2

    # Late rev=1 arriving completely after rev=2 returns on first lock without even inspecting config
    inspect_calls.clear()
    yt.reconcile_pot_provider_on_config_change(
        {'youtube_pot_provider': 'none'},
        tools_dir=tools_dir,
        rev=1,
    )
    assert inspect_calls == []
    running_proc.terminate.assert_not_called()
    assert 'bgutil-deno' in yt._managed_processes


def test_cleanup_managed_processes_blocks_new_spawns_and_registrations(tmp_path, monkeypatch):
    tools_dir = tmp_path / 'youtube_tools'
    server_dir = tools_dir / 'bgutil-deno' / 'server'
    server_dir.mkdir(parents=True)
    deno_bin = tools_dir / 'deno' / ('deno.exe' if yt.platform.system() == 'Windows' else 'deno')
    deno_bin.parent.mkdir(parents=True)
    deno_bin.write_text('deno', encoding='utf-8')

    monkeypatch.setattr(yt, '_get_bgutil_plugin_version', lambda: '2.0.2')
    monkeypatch.setattr(
        yt,
        '_resolve_deno_for_bgutil',
        lambda cfg, td=None: yt.RuntimeInfo(name='deno', path=str(deno_bin.resolve()), version='2.5.0', source='managed'),
    )
    monkeypatch.setattr(yt, '_ping_pot_server', lambda url, timeout=2.0: (False, ''))

    # 1) After _cleanup_managed_processes(), ensure_pot_provider aborts before registering flight or calling Popen
    yt._cleanup_managed_processes()
    popen_calls = []
    monkeypatch.setattr(yt.subprocess, 'Popen', lambda cmd, **kw: popen_calls.append(cmd) or MagicMock())
    after_cleanup_info = yt.ensure_pot_provider(
        {'youtube_pot_provider': 'bgutil-deno', 'youtube_pot_server_url': 'http://127.0.0.1:4416'},
        tools_dir=tools_dir,
    )
    assert after_cleanup_info.available is False
    assert '正在关闭' in after_cleanup_info.error
    assert popen_calls == []
    assert yt._in_flight_pot_configs == {}
    assert yt._managed_processes == {}

    # Reset shutdown flag cleanly for pre-Popen & post-Popen race subcases
    with yt._managed_procs_lock:
        yt._pot_shutting_down = False
        yt._pot_config_epoch = 0

    # 2) _cleanup_managed_processes() fires before Popen check -> aborts without Popen or backoff
    def _shutdown_before_popen(deno_path, cfg, td=None):
        yt._cleanup_managed_processes()
        return server_dir, False

    monkeypatch.setattr(yt, '_ensure_bgutil_deno_server_dir', _shutdown_before_popen)
    pre_popen_info = yt.ensure_pot_provider(
        {'youtube_pot_provider': 'bgutil-deno', 'youtube_pot_server_url': 'http://127.0.0.1:4416'},
        tools_dir=tools_dir,
    )
    assert pre_popen_info.available is False
    assert '正在关闭' in pre_popen_info.error
    assert popen_calls == []
    assert yt._managed_processes == {}
    assert yt._pot_init_backoff is None

    with yt._managed_procs_lock:
        yt._pot_shutting_down = False
        yt._pot_config_epoch = 0

    # 3) _cleanup_managed_processes() fires during/after Popen before registration -> immediately terminates & skips dict
    monkeypatch.setattr(yt, '_ensure_bgutil_deno_server_dir', lambda deno_path, cfg, td=None: (server_dir, False))
    raced_proc = MagicMock()
    raced_proc.pid = 82001
    raced_proc.poll.return_value = None

    def _popen_triggers_cleanup(cmd, **kw):
        yt._cleanup_managed_processes()
        return raced_proc

    monkeypatch.setattr(yt.subprocess, 'Popen', _popen_triggers_cleanup)
    post_popen_info = yt.ensure_pot_provider(
        {'youtube_pot_provider': 'bgutil-deno', 'youtube_pot_server_url': 'http://127.0.0.1:4416'},
        tools_dir=tools_dir,
    )
    assert post_popen_info.available is False
    assert '正在关闭' in post_popen_info.error
    raced_proc.terminate.assert_called_once()
    assert yt._managed_processes == {}
    assert yt._pot_init_backoff is None


def test_autoreload_atimer_cancels_plugin_coroutines_before_watched(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import biliup.app as app_mod
    import biliup.common.reload as reload_mod

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(reload_mod, 'is_docker', lambda: True)
    monkeypatch.setattr(reload_mod.AutoReload, '_is_any_file_changed', lambda self: True)
    monkeypatch.setattr(reload_mod.AutoReload, '_work_free', staticmethod(lambda: True))
    monkeypatch.setattr(reload_mod, '_restart_process', lambda: None)

    watched_observations = []

    async def _run():
        never_ends = asyncio.Event()
        active_task = asyncio.create_task(never_ends.wait())
        done_task = asyncio.create_task(asyncio.sleep(0))
        await done_task

        class BadTask:
            def done(self):
                return False

            def cancel(self):
                raise RuntimeError('cancel error should not abort reload')

        fake_plugin_info = SimpleNamespace(
            coroutines={
                'Youtube': active_task,
                'DonePlugin': done_task,
                'UninitPlugin': None,
                'BrokenTask': BadTask(),
            }
        )
        monkeypatch.setitem(app_mod.context, 'PluginInfo', fake_plugin_info)

        async def _watched_cleanup():
            watched_observations.append(('cancelling' if active_task.cancelling() else 'not_cancelling'))

        reloader = reload_mod.AutoReload(_watched_cleanup, interval=0)
        reloader.interval = 0
        reloader.triggered = True
        await reloader.atimer()
        assert watched_observations == ['cancelling']

        # Also verify None PluginInfo / None coroutines do not raise
        monkeypatch.setitem(app_mod.context, 'PluginInfo', SimpleNamespace(coroutines=None))
        reloader2 = reload_mod.AutoReload(lambda: watched_observations.append('none_ok'), interval=0)
        reloader2.interval = 0
        reloader2.triggered = True
        await reloader2.atimer()
        assert watched_observations == ['cancelling', 'none_ok']

        with pytest.raises(asyncio.CancelledError):
            await active_task

    asyncio.run(_run())


def test_autoreload_atimer_cancels_batch_check_timer_outer_and_inner_tasks(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import biliup.app as app_mod
    import biliup.common.reload as reload_mod
    from biliup.common.timer import Timer

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(reload_mod, 'is_docker', lambda: True)
    monkeypatch.setattr(reload_mod.AutoReload, '_is_any_file_changed', lambda self: True)
    monkeypatch.setattr(reload_mod.AutoReload, '_work_free', staticmethod(lambda: True))
    monkeypatch.setattr(reload_mod, '_restart_process', lambda: None)

    async def _run():
        callback_calls = 0
        first_tick = asyncio.Event()

        async def _batch_probe():
            nonlocal callback_calls
            callback_calls += 1
            first_tick.set()

        timer = Timer(func=_batch_probe, interval=0.2)
        outer_task = asyncio.create_task(timer.astart())
        await asyncio.wait_for(first_tick.wait(), timeout=2.0)
        assert timer.task is not None
        assert callback_calls == 1

        monkeypatch.setitem(app_mod.context, 'PluginInfo', SimpleNamespace(coroutines={'Twitch': outer_task}))
        observations = []

        async def _watched_cleanup():
            observations.append((bool(outer_task.cancelling()), bool(timer.task.cancelling())))

        reloader = reload_mod.AutoReload(_watched_cleanup, interval=0)
        reloader.interval = 0
        reloader.triggered = True
        await reloader.atimer()

        assert observations == [(True, True)]
        with pytest.raises(asyncio.CancelledError):
            await outer_task
        assert outer_task.cancelled() is True
        assert timer.task.cancelled() is True

        # Wait past timer.interval to verify no subsequent batch probe callbacks fire
        await asyncio.sleep(0.25)
        assert callback_calls == 1

    asyncio.run(_run())
