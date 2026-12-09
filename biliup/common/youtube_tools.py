import atexit
import contextlib
import hashlib
import importlib
import importlib.abc
import importlib.machinery
import importlib.metadata
import json
import logging
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.parse
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

logger = logging.getLogger('biliup')

DEFAULT_TOOLS_DIR_ENV = 'BILIUP_YOUTUBE_TOOLS_DIR'
DEFAULT_POT_SERVER_URL = 'http://127.0.0.1:4416'
PYPI_YT_DLP_URL = 'https://pypi.org/pypi/yt-dlp/json'
PYPI_EJS_URL_TEMPLATE = 'https://pypi.org/pypi/yt-dlp-ejs/{version}/json'
PYPI_EJS_LATEST_URL = 'https://pypi.org/pypi/yt-dlp-ejs/json'
DENO_LATEST_DOWNLOAD_TEMPLATE = 'https://github.com/denoland/deno/releases/latest/download/{asset}'
BGUTIL_RS_LATEST_API = 'https://api.github.com/repos/jim60105/bgutil-ytdlp-pot-provider-rs/releases/latest'
BGUTIL_RS_LATEST_DOWNLOAD_TEMPLATE = (
    'https://github.com/jim60105/bgutil-ytdlp-pot-provider-rs/releases/latest/download/{asset}'
)
BGUTIL_DENO_LATEST_API = 'https://api.github.com/repos/Brainicism/bgutil-ytdlp-pot-provider/releases/latest'

_ALLOWED_PROXY_SCHEMES = frozenset({'http', 'https', 'socks4', 'socks4a', 'socks5', 'socks5h'})
_MANAGED_LOOPBACK_HOSTS = frozenset({'127.0.0.1', 'localhost', '::1'})
_MIN_RUNTIME_VERSIONS: Dict[str, Tuple[int, ...]] = {
    'deno': (2, 3, 0),
    'node': (22, 0, 0),
    'bun': (1, 2, 11),
    'quickjs': (2023, 12, 9),
}
_DENO_DOWNLOAD_BACKOFF_SECONDS = 300.0
_EXCLUDED_BINARY_EXTENSIONS = (
    '.sha256', '.sha256sum', '.sig', '.asc', '.txt', '.md',
    '.so', '.dylib', '.dll', '.lib', '.a',
    '.deb', '.rpm', '.pkg', '.msi', '.apk',
)

_tools_lock = threading.RLock()
_yt_dlp_download_lock = threading.Lock()
_yt_dlp_update_lock = threading.RLock()
_active_yt_dlp_jobs = 0
_active_jobs_lock = threading.Lock()
_managed_procs_lock = threading.Lock()
_pending_yt_dlp_reload = False
_pending_override_swap: Optional[Tuple[Path, Path]] = None
_pending_obsolete_cleanup: Optional[Path] = None
_last_deferred_update_error: Optional[str] = None
_PENDING_UPDATE_MARKER = 'pending_yt_dlp_update.json'
_deno_download_backoff: Optional[Tuple[float, Tuple[Optional[str], Optional[str]], str]] = None
_managed_processes: Dict[str, Tuple[str, subprocess.Popen]] = {}
_last_logged_signature: Optional[str] = None
_active_override_path: Optional[str] = None
_active_override_finder: Optional['_YtDlpOverrideFinder'] = None
_cached_builtin_yt_dlp_version: Optional[str] = None
_cached_builtin_ejs_version: Optional[str] = None
_binary_version_cache: Dict[Tuple[str, int], str] = {}


class _YtDlpOverrideFinder(importlib.abc.MetaPathFinder):
    """MetaPathFinder placed ahead of PyiFrozenImporter so override wheels work in PyInstaller builds."""

    def __init__(self, override_dir: str):
        self.override_dir = override_dir

    @staticmethod
    def _is_target(fullname: str) -> bool:
        return (
            fullname == 'yt_dlp'
            or fullname.startswith('yt_dlp.')
            or fullname == 'yt_dlp_ejs'
            or fullname.startswith('yt_dlp_ejs.')
        )

    def find_spec(self, fullname, path=None, target=None):
        if not self._is_target(fullname):
            return None
        search_path = path if path is not None else [self.override_dir]
        return importlib.machinery.PathFinder.find_spec(fullname, search_path, target)


@dataclass
class RuntimeInfo:
    name: str
    path: str
    version: str
    source: str  # 'custom' | 'system' | 'managed'
    downloaded: bool = False


@dataclass
class PotServiceInfo:
    provider: str  # 'none' | 'bgutil-rs' | 'bgutil-deno' | 'external'
    base_url: Optional[str]
    available: bool
    version: str = ''
    pid: Optional[int] = None
    downloaded: bool = False
    started: bool = False
    reused: bool = False
    error: str = ''


def get_tools_dir(tools_dir: Optional[Path] = None) -> Path:
    if tools_dir is not None:
        return Path(tools_dir)
    env_dir = os.environ.get(DEFAULT_TOOLS_DIR_ENV)
    if env_dir:
        return Path(env_dir)
    return Path('./data/youtube_tools')


def _parse_version_tuple(version: Optional[str]) -> Tuple[int, ...]:
    if not version:
        return (0,)
    parts = [int(x) for x in re.findall(r'\d+', str(version))]
    return tuple(parts) if parts else (0,)


def validate_proxy_url(proxy: Optional[str]) -> Optional[str]:
    val = (proxy or '').strip()
    if not val:
        return None
    if any(ord(ch) < 32 for ch in val):
        raise ValueError('代理地址包含非法控制字符')
    parsed = urllib.parse.urlparse(val)
    if parsed.scheme.lower() not in _ALLOWED_PROXY_SCHEMES or not parsed.hostname:
        raise ValueError(
            '代理地址格式无效（仅支持 http/https/socks4/socks5 协议且需包含主机名）'
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError('代理地址端口号无效') from exc
    if port == 0:
        raise ValueError('代理地址端口号无效')
    return val


def _normalize_mirror_url(url: str, mirror_prefix: Optional[str]) -> str:
    prefix = (mirror_prefix or '').strip()
    if not prefix:
        return url
    if not url.startswith('https://github.com/'):
        return url
    parsed = urllib.parse.urlparse(prefix)
    if parsed.scheme.lower() != 'https' or not parsed.hostname:
        raise ValueError(f'GitHub 镜像前缀必须使用安全的 https:// 协议: {prefix}')
    if not prefix.endswith('/'):
        prefix = prefix + '/'
    return f'{prefix}{url}'


def _build_requests_session(proxy: Optional[str] = None) -> requests.Session:
    session = requests.Session()
    session.headers.update({'User-Agent': 'biliup-youtube-tools/1.0'})
    proxy_val = validate_proxy_url(proxy)
    if proxy_val:
        # Explicit proxy must take precedence over environment HTTP_PROXY/HTTPS_PROXY
        session.trust_env = False
        session.proxies = {
            'http': proxy_val,
            'https': proxy_val,
        }
    return session


def _get_effective_proxy(cfg: Optional[Dict[str, Any]] = None) -> Optional[str]:
    if cfg:
        val = cfg.get('youtube_tool_proxy')
        if isinstance(val, str) and val.strip():
            return validate_proxy_url(val)
    return None


def _get_effective_mirror(cfg: Optional[Dict[str, Any]] = None) -> Optional[str]:
    if cfg:
        val = cfg.get('youtube_github_mirror')
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _sanitize_filename(name: str) -> str:
    normalized = str(name or '').replace('\\', '/')
    cleaned = Path(normalized).name
    if not cleaned or cleaned in ('.', '..') or any(ord(ch) < 32 for ch in cleaned):
        raise ValueError(f'检测到非法文件名: {name!r}')
    return cleaned


def _safe_extract_zip(zip_path: Path, target_dir: Path) -> None:
    target_resolved = target_dir.resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, 'r') as zf:
        for member in zf.infolist():
            unix_mode = (member.external_attr >> 16) & 0o170000
            if unix_mode == stat.S_IFLNK:
                raise ValueError(f'压缩包包含不允许的符号链接: {member.filename}')
            member_path = (target_dir / member.filename).resolve()
            try:
                member_path.relative_to(target_resolved)
            except ValueError as exc:
                raise ValueError(f'检测到不安全的压缩包路径: {member.filename}') from exc
        zf.extractall(target_dir)


def _safe_extract_tar(tar_path: Path, target_dir: Path) -> None:
    target_resolved = target_dir.resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tar_path, 'r:*') as tf:
        members = tf.getmembers()
        for member in members:
            if (
                member.issym()
                or member.islnk()
                or member.isdev()
                or member.ischr()
                or member.isblk()
                or member.isfifo()
            ):
                raise ValueError(f'归档包包含不允许的链接或特殊文件: {member.name}')
            if os.path.isabs(member.name):
                raise ValueError(f'检测到绝对路径归档成员: {member.name}')
            member_path = (target_dir / member.name).resolve()
            try:
                member_path.relative_to(target_resolved)
            except ValueError as exc:
                raise ValueError(f'检测到不安全的归档路径: {member.name}') from exc
        if sys.version_info >= (3, 12):
            tf.extractall(target_dir, members=members, filter='data')
        else:
            tf.extractall(target_dir, members=members)


def _atomic_replace_dir(staging_dir: Path, target_dir: Path) -> None:
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    backup_dir = target_dir.parent / f'.{target_dir.name}.bak-{int(time.time() * 1000)}'
    moved_old = False
    try:
        if target_dir.exists():
            shutil.move(str(target_dir), str(backup_dir))
            moved_old = True
        shutil.move(str(staging_dir), str(target_dir))
    except Exception:
        if moved_old and backup_dir.exists() and not target_dir.exists():
            try:
                shutil.move(str(backup_dir), str(target_dir))
            except Exception as restore_err:
                logger.error(
                    f'[YouTube工具] 替换失败且回滚旧目录失败，已保留备份目录 {backup_dir} 以便手动恢复: {restore_err}'
                )
        raise
    finally:
        # Only remove backup when target_dir is confirmed present; never delete the only remaining copy
        if backup_dir.exists() and target_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)


def _parse_sha256_text(text: str) -> Optional[str]:
    match = re.search(r'\b([0-9a-fA-F]{64})\b', text or '')
    return match.group(1).lower() if match else None


def _fetch_sha256_checksum(
    raw_checksum_url: str,
    proxy: Optional[str] = None,
    mirror: Optional[str] = None,
) -> Optional[str]:
    """Fetch SHA256 digest from upstream GitHub first (tamper-resistant), falling back to mirror if needed."""
    candidate_urls = [raw_checksum_url]
    if mirror:
        mirrored = _normalize_mirror_url(raw_checksum_url, mirror)
        if mirrored != raw_checksum_url:
            candidate_urls.append(mirrored)
    for url in candidate_urls:
        try:
            with _build_requests_session(proxy) as session:
                resp = session.get(url, timeout=20, allow_redirects=True)
                if resp.status_code == 200:
                    digest = _parse_sha256_text(resp.text)
                    if digest:
                        return digest
        except Exception:
            continue
    return None


def _download_file(
    url: str,
    dest: Path,
    proxy: Optional[str] = None,
    expected_sha256: Optional[str] = None,
    timeout: int = 120,
) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    hasher = hashlib.sha256() if expected_sha256 else None
    with _build_requests_session(proxy) as session:
        with session.get(url, stream=True, timeout=timeout, allow_redirects=True) as resp:
            resp.raise_for_status()
            with open(dest, 'wb') as f:
                for chunk in resp.iter_content(chunk_size=1024 * 64):
                    if chunk:
                        f.write(chunk)
                        if hasher is not None:
                            hasher.update(chunk)
    if hasher is not None and expected_sha256:
        actual = hasher.hexdigest().lower()
        if actual != expected_sha256.lower():
            dest.unlink(missing_ok=True)
            raise ValueError(f'SHA256 校验失败: 期望 {expected_sha256}, 实际 {actual}')
    return dest


def _make_executable(path: Path) -> None:
    if platform.system() != 'Windows' and path.exists():
        mode = path.stat().st_mode
        path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _probe_binary_version(binary_path: str, args: Optional[List[str]] = None) -> str:
    cache_key: Optional[Tuple[str, int]] = None
    if args is None:
        try:
            cache_key = (binary_path, os.stat(binary_path).st_mtime_ns)
            if cache_key in _binary_version_cache:
                return _binary_version_cache[cache_key]
        except OSError:
            pass
    cmd = [binary_path] + (args or ['--version'])
    try:
        completed = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=10,
            check=False,
        )
        if completed.returncode == 0:
            first_line = (completed.stdout or '').strip().splitlines()
            if first_line:
                ver = first_line[0].strip()
                if cache_key is not None:
                    _binary_version_cache[cache_key] = ver
                return ver
    except Exception:
        pass
    return ''


def _read_manifest(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_manifest(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# yt-dlp + yt-dlp-ejs isolated override & self-updater
# ---------------------------------------------------------------------------

def _get_yt_dlp_override_dir(tools_dir: Optional[Path] = None) -> Path:
    return get_tools_dir(tools_dir) / 'yt-dlp'


def get_builtin_yt_dlp_version(tools_dir: Optional[Path] = None) -> str:
    global _cached_builtin_yt_dlp_version
    if _cached_builtin_yt_dlp_version is not None:
        return _cached_builtin_yt_dlp_version
    override_resolved = str(_get_yt_dlp_override_dir(tools_dir).resolve())
    search_paths = [
        p for p in sys.path
        if os.path.abspath(p or '.') != override_resolved and p != _active_override_path
    ]
    for dist in importlib.metadata.distributions(path=search_paths):
        name = (dist.metadata.get('Name') or '').lower()
        if name == 'yt-dlp':
            _cached_builtin_yt_dlp_version = dist.version
            return _cached_builtin_yt_dlp_version
    try:
        import yt_dlp.version as yv
        _cached_builtin_yt_dlp_version = getattr(yv, '__version__', '0')
        return _cached_builtin_yt_dlp_version
    except Exception:
        return '0'


def get_builtin_ejs_version(tools_dir: Optional[Path] = None) -> str:
    global _cached_builtin_ejs_version
    if _cached_builtin_ejs_version is not None:
        return _cached_builtin_ejs_version
    override_resolved = str(_get_yt_dlp_override_dir(tools_dir).resolve())
    search_paths = [
        p for p in sys.path
        if os.path.abspath(p or '.') != override_resolved and p != _active_override_path
    ]
    for dist in importlib.metadata.distributions(path=search_paths):
        name = (dist.metadata.get('Name') or '').lower()
        if name == 'yt-dlp-ejs':
            _cached_builtin_ejs_version = dist.version
            return _cached_builtin_ejs_version
    try:
        import yt_dlp_ejs
        _cached_builtin_ejs_version = getattr(yt_dlp_ejs, '__version__', getattr(yt_dlp_ejs, 'version', ''))
        return _cached_builtin_ejs_version
    except Exception:
        return ''


def get_override_yt_dlp_info(tools_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    override_dir = _get_yt_dlp_override_dir(tools_dir)
    manifest = _read_manifest(override_dir / 'manifest.json')
    if not manifest.get('yt_dlp_version'):
        return None
    if not (override_dir / 'yt_dlp' / '__init__.py').exists():
        return None
    return manifest


def _set_override_sys_path(override_dir: Optional[Path]) -> bool:
    """Install/remove override path and MetaPathFinder (returns True if active target changed)."""
    global _active_override_path, _active_override_finder
    new_resolved = str(override_dir.resolve()) if override_dir is not None else None
    changed = new_resolved != _active_override_path

    if _active_override_finder is not None:
        sys.meta_path[:] = [f for f in sys.meta_path if f is not _active_override_finder]
        _active_override_finder = None
    if _active_override_path:
        sys.path[:] = [p for p in sys.path if p != _active_override_path]
        _active_override_path = None

    if new_resolved is not None:
        sys.path[:] = [p for p in sys.path if os.path.abspath(p or '.') != new_resolved]
        sys.path.insert(0, new_resolved)
        finder = _YtDlpOverrideFinder(new_resolved)
        sys.meta_path.insert(0, finder)
        _active_override_path = new_resolved
        _active_override_finder = finder

    importlib.invalidate_caches()
    return changed


def _evict_yt_dlp_modules_locked() -> None:
    """Must be called with _active_jobs_lock held while _active_yt_dlp_jobs == 0."""
    for mod_name in list(sys.modules.keys()):
        if (
            mod_name == 'yt_dlp'
            or mod_name.startswith('yt_dlp.')
            or mod_name == 'yt_dlp_ejs'
            or mod_name.startswith('yt_dlp_ejs.')
            or mod_name == 'yt_dlp_plugins'
            or mod_name.startswith('yt_dlp_plugins.')
        ):
            sys.modules.pop(mod_name, None)
    # Remove stale PluginFinder entries added by previous yt_dlp.plugins imports
    sys.meta_path[:] = [
        finder for finder in sys.meta_path
        if not (
            type(finder).__name__ == 'PluginFinder'
            and getattr(type(finder), '__module__', '').startswith('yt_dlp')
        )
    ]
    importlib.invalidate_caches()


def _get_pending_update_marker_path(override_dir: Path) -> Path:
    return override_dir.parent / _PENDING_UPDATE_MARKER


def _clear_pending_update_marker(override_dir: Path) -> None:
    try:
        _get_pending_update_marker_path(override_dir).unlink(missing_ok=True)
    except OSError:
        pass


def _write_pending_update_marker(
    override_dir: Path,
    staging_dir: Path,
    yt_dlp_version: str,
    yt_dlp_ejs_version: str,
) -> None:
    _write_manifest(
        _get_pending_update_marker_path(override_dir),
        {
            'staging_dir': staging_dir.name,
            'yt_dlp_version': yt_dlp_version,
            'yt_dlp_ejs_version': yt_dlp_ejs_version,
            'updated_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        },
    )


def _read_valid_staged_override(override_dir: Path, staging_dir: Path) -> Optional[Dict[str, Any]]:
    try:
        parent_resolved = override_dir.parent.resolve()
        staged_resolved = staging_dir.resolve()
        if staged_resolved.parent != parent_resolved or not staged_resolved.is_dir():
            return None
    except OSError:
        return None
    if not (staging_dir / 'yt_dlp' / '__init__.py').is_file():
        return None
    manifest = _read_manifest(staging_dir / 'manifest.json')
    if not manifest or not manifest.get('yt_dlp_version'):
        return None
    return manifest


def _recover_persisted_pending_update_locked(tools_dir: Optional[Path] = None) -> None:
    """Promote a persisted staged yt-dlp update after restart when idle; requires _yt_dlp_update_lock & _active_jobs_lock."""
    global _last_deferred_update_error
    if _active_yt_dlp_jobs > 0 or _pending_override_swap is not None:
        return
    override_dir = _get_yt_dlp_override_dir(tools_dir)
    marker_path = _get_pending_update_marker_path(override_dir)
    if not marker_path.is_file():
        return
    marker = _read_manifest(marker_path)
    staging_name = str((marker or {}).get('staging_dir') or '').strip()
    if not staging_name or Path(staging_name).name != staging_name or staging_name in ('.', '..'):
        _clear_pending_update_marker(override_dir)
        return
    staging_dir = override_dir.parent / staging_name
    staged_manifest = _read_valid_staged_override(override_dir, staging_dir)
    if not staged_manifest:
        shutil.rmtree(staging_dir, ignore_errors=True)
        _clear_pending_update_marker(override_dir)
        return

    staged_ver = str(staged_manifest.get('yt_dlp_version') or '0')
    builtin_ver = get_builtin_yt_dlp_version(tools_dir)
    installed_manifest = get_override_yt_dlp_info(tools_dir)
    installed_ver = str((installed_manifest or {}).get('yt_dlp_version') or '0')
    current_max_ver = (
        installed_ver
        if _parse_version_tuple(installed_ver) > _parse_version_tuple(builtin_ver)
        else builtin_ver
    )
    if _parse_version_tuple(staged_ver) > _parse_version_tuple(current_max_ver):
        try:
            _atomic_replace_dir(staging_dir, override_dir)
            _set_override_sys_path(override_dir)
            _evict_yt_dlp_modules_locked()
            _last_deferred_update_error = None
            logger.info(
                f'[YouTube工具] 重启恢复已暂存的 yt-dlp 更新 ({staged_ver}) 并切换至 {override_dir}'
            )
        except Exception as exc:
            _last_deferred_update_error = str(exc)
            logger.exception(f'[YouTube工具] 启动恢复暂存 yt-dlp 更新失败，已保留原版本: {exc}')
            shutil.rmtree(staging_dir, ignore_errors=True)
    else:
        shutil.rmtree(staging_dir, ignore_errors=True)
    _clear_pending_update_marker(override_dir)


def _apply_pending_override_ops_locked() -> bool:
    """Must be called with _active_jobs_lock held while _active_yt_dlp_jobs == 0. Never raises into caller jobs."""
    global _pending_yt_dlp_reload, _pending_override_swap, _pending_obsolete_cleanup, _last_deferred_update_error
    did_work = False

    if _pending_override_swap is not None:
        staging_dir, override_dir = _pending_override_swap
        _pending_override_swap = None
        _pending_obsolete_cleanup = None
        if staging_dir.exists():
            try:
                _atomic_replace_dir(staging_dir, override_dir)
                _set_override_sys_path(override_dir)
                _evict_yt_dlp_modules_locked()
                _last_deferred_update_error = None
                did_work = True
            except Exception as exc:
                _last_deferred_update_error = str(exc)
                logger.exception(
                    f'[YouTube工具] 延迟应用 yt-dlp 更新失败，已保留原版本并清理暂存目录: {exc}'
                )
                shutil.rmtree(staging_dir, ignore_errors=True)
        _clear_pending_update_marker(override_dir)
    elif _pending_obsolete_cleanup is not None:
        obsolete_dir = _pending_obsolete_cleanup
        _pending_obsolete_cleanup = None
        try:
            _set_override_sys_path(None)
            _evict_yt_dlp_modules_locked()
            shutil.rmtree(obsolete_dir, ignore_errors=True)
            _clear_pending_update_marker(obsolete_dir)
            did_work = True
        except Exception as exc:
            logger.warning(f'[YouTube工具] 延迟清理旧版 yt-dlp 缓存失败: {exc}')

    if _pending_yt_dlp_reload:
        _evict_yt_dlp_modules_locked()
        _pending_yt_dlp_reload = False
        did_work = True

    return did_work


def has_active_yt_dlp_jobs() -> bool:
    with _active_jobs_lock:
        return _active_yt_dlp_jobs > 0


def _reload_yt_dlp_modules_if_idle() -> bool:
    global _pending_yt_dlp_reload
    with _active_jobs_lock:
        if _active_yt_dlp_jobs > 0:
            _pending_yt_dlp_reload = True
            return False
        _apply_pending_override_ops_locked()
        _evict_yt_dlp_modules_locked()
        _pending_yt_dlp_reload = False
        return True


def _flush_pending_reload_if_idle() -> bool:
    with _active_jobs_lock:
        if _active_yt_dlp_jobs > 0:
            return False
        if not (_pending_yt_dlp_reload or _pending_override_swap or _pending_obsolete_cleanup):
            return False
        return _apply_pending_override_ops_locked()


def activate_yt_dlp_override(tools_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Compare builtin vs override yt-dlp version; always prefer newer and clean obsolete overrides."""
    global _pending_obsolete_cleanup, _pending_override_swap
    with _yt_dlp_update_lock:
        with _active_jobs_lock:
            _recover_persisted_pending_update_locked(tools_dir)
        override_dir = _get_yt_dlp_override_dir(tools_dir)
        had_yt_dlp_loaded = 'yt_dlp' in sys.modules
        builtin_ver = get_builtin_yt_dlp_version(tools_dir)
        builtin_ejs_ver = get_builtin_ejs_version(tools_dir)
        manifest = get_override_yt_dlp_info(tools_dir)

        if manifest:
            override_ver = str(manifest.get('yt_dlp_version', '0'))
            override_ejs_ver = str(manifest.get('yt_dlp_ejs_version', ''))
            if _parse_version_tuple(override_ver) > _parse_version_tuple(builtin_ver):
                changed = _set_override_sys_path(override_dir)
                if changed and (had_yt_dlp_loaded or 'yt_dlp' in sys.modules or 'yt_dlp_ejs' in sys.modules):
                    _reload_yt_dlp_modules_if_idle()
                return {
                    'source': 'override',
                    'current_version': override_ver,
                    'current_ejs_version': override_ejs_ver,
                    'builtin_version': builtin_ver,
                    'builtin_ejs_version': builtin_ejs_ver,
                    'override_dir': str(override_dir),
                }
            # Builtin release is newer than or equal to local override -> switch back & clean up safely when idle
            with _active_jobs_lock:
                if _active_yt_dlp_jobs > 0:
                    if _pending_override_swap is not None and _pending_override_swap[0].exists():
                        shutil.rmtree(_pending_override_swap[0], ignore_errors=True)
                    _pending_override_swap = None
                    _clear_pending_update_marker(override_dir)
                    _pending_obsolete_cleanup = override_dir
                    logger.info(
                        f'[YouTube工具] 检测到内置 yt-dlp ({builtin_ver}) 已高于或等于本地缓存版 '
                        f'({override_ver})，将在活跃任务结束后切回内置版本并清理旧缓存 {override_dir}'
                    )
                else:
                    changed = _set_override_sys_path(None)
                    if changed and ('yt_dlp' in sys.modules or 'yt_dlp_ejs' in sys.modules):
                        _evict_yt_dlp_modules_locked()
                    try:
                        shutil.rmtree(override_dir, ignore_errors=True)
                        logger.info(
                            f'[YouTube工具] 检测到内置 yt-dlp ({builtin_ver}) 已高于或等于本地缓存版 '
                            f'({override_ver})，已自动切回内置版本并清理旧缓存目录 {override_dir}'
                        )
                    except Exception as exc:
                        logger.warning(f'[YouTube工具] 清理旧版 yt-dlp 缓存目录失败: {exc}')
        else:
            changed = _set_override_sys_path(None)
            if changed and ('yt_dlp' in sys.modules or 'yt_dlp_ejs' in sys.modules):
                _reload_yt_dlp_modules_if_idle()

        return {
            'source': 'builtin',
            'current_version': builtin_ver,
            'current_ejs_version': builtin_ejs_ver,
            'builtin_version': builtin_ver,
            'builtin_ejs_version': builtin_ejs_ver,
            'override_dir': str(override_dir),
        }


def get_yt_dlp(tools_dir: Optional[Path] = None):
    _flush_pending_reload_if_idle()
    activate_yt_dlp_override(tools_dir)
    _flush_pending_reload_if_idle()
    import yt_dlp
    return yt_dlp


@contextlib.contextmanager
def track_yt_dlp_job():
    global _active_yt_dlp_jobs
    with _active_jobs_lock:
        if _active_yt_dlp_jobs == 0 and (_pending_yt_dlp_reload or _pending_override_swap or _pending_obsolete_cleanup):
            _apply_pending_override_ops_locked()
        _active_yt_dlp_jobs += 1
    try:
        yield
    finally:
        with _active_jobs_lock:
            _active_yt_dlp_jobs = max(0, _active_yt_dlp_jobs - 1)
            if _active_yt_dlp_jobs == 0 and (_pending_yt_dlp_reload or _pending_override_swap or _pending_obsolete_cleanup):
                _apply_pending_override_ops_locked()


def _extract_ejs_pin_from_requires(requires_dist: Optional[List[str]]) -> Optional[str]:
    if not requires_dist:
        return None
    for req in requires_dist:
        if not isinstance(req, str):
            continue
        match = re.match(r'^yt-dlp-ejs\s*==\s*([0-9A-Za-z.\-]+)', req.strip(), re.IGNORECASE)
        if match:
            return match.group(1)
    return None


def _select_pure_python_wheel(urls: List[Dict[str, Any]]) -> Tuple[str, str]:
    candidates = [
        item for item in urls
        if item.get('packagetype') == 'bdist_wheel'
        and str(item.get('filename', '')).endswith('py3-none-any.whl')
    ] or [
        item for item in urls
        if item.get('packagetype') == 'bdist_wheel'
    ]
    for item in candidates:
        url = str(item.get('url') or '')
        sha256 = str((item.get('digests') or {}).get('sha256') or '').strip()
        if not url.startswith('https://'):
            raise RuntimeError(f'PyPI wheel 下载链接不是 HTTPS: {url}')
        if not sha256:
            raise RuntimeError(f'PyPI wheel 缺少 SHA256 校验摘要: {item.get("filename")}')
        return url, sha256
    raise RuntimeError('PyPI 响应中未找到可用的 wheel 包')


def check_yt_dlp_update(
    cfg: Optional[Dict[str, Any]] = None,
    tools_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    state = activate_yt_dlp_override(tools_dir)
    proxy = _get_effective_proxy(cfg)
    with _build_requests_session(proxy) as session:
        resp = session.get(PYPI_YT_DLP_URL, timeout=20)
        resp.raise_for_status()
        payload = resp.json()
    info = payload.get('info') or {}
    latest_version = str(info.get('version') or '')
    latest_ejs_version = _extract_ejs_pin_from_requires(info.get('requires_dist')) or ''
    has_update = _parse_version_tuple(latest_version) > _parse_version_tuple(state['current_version'])
    return {
        **state,
        'latest_version': latest_version,
        'latest_ejs_version': latest_ejs_version,
        'has_update': has_update,
    }


def update_yt_dlp(
    cfg: Optional[Dict[str, Any]] = None,
    tools_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    global _pending_override_swap, _pending_yt_dlp_reload, _pending_obsolete_cleanup, _last_deferred_update_error
    with _yt_dlp_download_lock:
        proxy = _get_effective_proxy(cfg)
        override_dir = _get_yt_dlp_override_dir(tools_dir)
        state = activate_yt_dlp_override(tools_dir)

        logger.info('[YouTube工具] 正在从 PyPI 获取最新 yt-dlp 与配套 yt-dlp-ejs 版本信息...')
        with _build_requests_session(proxy) as session:
            resp = session.get(PYPI_YT_DLP_URL, timeout=25)
            resp.raise_for_status()
            payload = resp.json()
            info = payload.get('info') or {}
            latest_version = str(info.get('version') or '')
            if not latest_version:
                raise RuntimeError('无法从 PyPI 获取最新 yt-dlp 版本号')

            if _parse_version_tuple(latest_version) <= _parse_version_tuple(state['current_version']):
                # Keep newer local override intact even if PyPI yanked/reverted a release
                if state['source'] == 'builtin' and override_dir.exists():
                    with _yt_dlp_update_lock:
                        with _active_jobs_lock:
                            if _active_yt_dlp_jobs > 0:
                                if _pending_override_swap is not None and _pending_override_swap[0].exists():
                                    shutil.rmtree(_pending_override_swap[0], ignore_errors=True)
                                _pending_override_swap = None
                                _pending_obsolete_cleanup = override_dir
                            else:
                                _set_override_sys_path(None)
                                _evict_yt_dlp_modules_locked()
                                shutil.rmtree(override_dir, ignore_errors=True)
                label = '内置' if state['source'] == 'builtin' else '当前本地更新版'
                return {
                    'updated': False,
                    'reloaded': False,
                    'current_version': state['current_version'],
                    'current_ejs_version': state['current_ejs_version'],
                    'latest_version': latest_version,
                    'source': state['source'],
                    'override_dir': str(override_dir),
                    'message': f'{label} yt-dlp ({state["current_version"]}) 已是最新或更高版本，无需重复下载。',
                }

            yt_dlp_whl_url, yt_dlp_sha256 = _select_pure_python_wheel(payload.get('urls') or [])
            ejs_pin = _extract_ejs_pin_from_requires(info.get('requires_dist'))
            ejs_api_url = (
                PYPI_EJS_URL_TEMPLATE.format(version=urllib.parse.quote(ejs_pin, safe=''))
                if ejs_pin
                else PYPI_EJS_LATEST_URL
            )

            ejs_resp = session.get(ejs_api_url, timeout=25)
            ejs_resp.raise_for_status()
            ejs_payload = ejs_resp.json()

        ejs_version = str((ejs_payload.get('info') or {}).get('version') or ejs_pin or '')
        ejs_whl_url, ejs_sha256 = _select_pure_python_wheel(ejs_payload.get('urls') or [])

        override_dir.parent.mkdir(parents=True, exist_ok=True)
        staging_dir = Path(tempfile.mkdtemp(prefix='.yt-dlp-staging-', dir=str(override_dir.parent)))
        dl_dir = Path(tempfile.mkdtemp(prefix='.yt-dlp-dl-', dir=str(override_dir.parent)))
        try:
            logger.info(
                f'[YouTube工具] 正在下载 yt-dlp {latest_version} 与 yt-dlp-ejs {ejs_version} 至 {override_dir} ...'
            )
            yt_whl_path = _download_file(
                yt_dlp_whl_url,
                dl_dir / 'yt_dlp.whl',
                proxy=proxy,
                expected_sha256=yt_dlp_sha256,
            )
            ejs_whl_path = _download_file(
                ejs_whl_url,
                dl_dir / 'yt_dlp_ejs.whl',
                proxy=proxy,
                expected_sha256=ejs_sha256,
            )
            _safe_extract_zip(yt_whl_path, staging_dir)
            _safe_extract_zip(ejs_whl_path, staging_dir)
            if not (staging_dir / 'yt_dlp' / '__init__.py').exists():
                raise RuntimeError('下载的 yt-dlp wheel 缺少 yt_dlp/__init__.py')
            _write_manifest(
                staging_dir / 'manifest.json',
                {
                    'yt_dlp_version': latest_version,
                    'yt_dlp_ejs_version': ejs_version,
                    'updated_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                },
            )
            with _yt_dlp_update_lock:
                with _active_jobs_lock:
                    # Recheck against current builtin, installed override, and any pending staged version to prevent downgrades
                    eff_ver = get_builtin_yt_dlp_version(tools_dir)
                    eff_ejs = get_builtin_ejs_version(tools_dir)
                    eff_source = 'builtin'
                    installed_manifest = get_override_yt_dlp_info(tools_dir)
                    if installed_manifest:
                        inst_ver = str(installed_manifest.get('yt_dlp_version') or '0')
                        if _parse_version_tuple(inst_ver) > _parse_version_tuple(eff_ver):
                            eff_ver = inst_ver
                            eff_ejs = str(installed_manifest.get('yt_dlp_ejs_version') or '')
                            eff_source = 'override'
                    if _pending_override_swap is not None and _pending_override_swap[1] == override_dir:
                        pending_manifest = _read_valid_staged_override(override_dir, _pending_override_swap[0])
                        if pending_manifest:
                            pend_ver = str(pending_manifest.get('yt_dlp_version') or '0')
                            if _parse_version_tuple(pend_ver) > _parse_version_tuple(eff_ver):
                                eff_ver = pend_ver
                                eff_ejs = str(pending_manifest.get('yt_dlp_ejs_version') or '')
                                eff_source = 'override'

                    if _parse_version_tuple(latest_version) <= _parse_version_tuple(eff_ver):
                        shutil.rmtree(staging_dir, ignore_errors=True)
                        label = '内置' if eff_source == 'builtin' else '当前本地更新版'
                        return {
                            'updated': False,
                            'reloaded': False,
                            'current_version': eff_ver,
                            'current_ejs_version': eff_ejs,
                            'latest_version': latest_version,
                            'source': eff_source,
                            'override_dir': str(override_dir),
                            'message': f'{label} yt-dlp ({eff_ver}) 已是最新或更高版本，无需重复下载。',
                        }

                    _pending_obsolete_cleanup = None
                    if _active_yt_dlp_jobs > 0:
                        _write_pending_update_marker(override_dir, staging_dir, latest_version, ejs_version)
                        if _pending_override_swap is not None and _pending_override_swap[0].exists():
                            shutil.rmtree(_pending_override_swap[0], ignore_errors=True)
                        _pending_override_swap = (staging_dir, override_dir)
                        _pending_yt_dlp_reload = True
                        _last_deferred_update_error = None
                        reloaded = False
                    else:
                        if _pending_override_swap is not None and _pending_override_swap[0].exists():
                            shutil.rmtree(_pending_override_swap[0], ignore_errors=True)
                        _pending_override_swap = None
                        _clear_pending_update_marker(override_dir)
                        _atomic_replace_dir(staging_dir, override_dir)
                        _set_override_sys_path(override_dir)
                        _evict_yt_dlp_modules_locked()
                        _pending_yt_dlp_reload = False
                        _last_deferred_update_error = None
                        reloaded = True
        except Exception:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise
        finally:
            shutil.rmtree(dl_dir, ignore_errors=True)

        logger.info(
            f'[YouTube工具] yt-dlp 已更新至 {latest_version}（同步更新 yt-dlp-ejs {ejs_version}），'
            f'存放于 {override_dir}，热重载={reloaded}'
        )
        msg = (
            f'已更新至 yt-dlp {latest_version}（含 yt-dlp-ejs {ejs_version}）并立即生效。'
            if reloaded
            else f'已更新至 yt-dlp {latest_version}（含 yt-dlp-ejs {ejs_version}），当前有任务运行中，将在任务结束后自动生效。'
        )
        return {
            'updated': True,
            'reloaded': reloaded,
            'current_version': latest_version,
            'current_ejs_version': ejs_version,
            'latest_version': latest_version,
            'source': 'override',
            'override_dir': str(override_dir),
            'message': msg,
        }


# ---------------------------------------------------------------------------
# JS Runtime detection / reuse / Deno auto-download
# ---------------------------------------------------------------------------

def _detect_runtime_kind_from_path(binary_path: str) -> Optional[str]:
    stem = Path(binary_path).stem.lower()
    if stem == 'deno' or stem.startswith('deno-') or stem.startswith('deno_'):
        return 'deno'
    if stem == 'bun' or stem.startswith('bun-') or stem.startswith('bun_'):
        return 'bun'
    if stem in ('node', 'nodejs') or stem.startswith('node-') or stem.startswith('node_'):
        return 'node'
    if stem in ('qjs', 'quickjs', 'qjs-ng') or stem.startswith('quickjs'):
        return 'quickjs'
    return None


def _find_system_binary(name: str) -> Optional[str]:
    found = shutil.which(name)
    if found:
        return found
    if name == 'deno':
        ext = '.exe' if platform.system() == 'Windows' else ''
        candidate = Path.home() / '.deno' / 'bin' / f'deno{ext}'
        if candidate.is_file():
            return str(candidate)
    if name == 'bun':
        ext = '.exe' if platform.system() == 'Windows' else ''
        candidate = Path.home() / '.bun' / 'bin' / f'bun{ext}'
        if candidate.is_file():
            return str(candidate)
    return None


def _normalize_supported_arch() -> str:
    machine = platform.machine().lower()
    if machine in ('x86_64', 'amd64'):
        return 'x86_64'
    if machine in ('arm64', 'aarch64'):
        return 'aarch64'
    raise RuntimeError(f'暂不支持自动下载当前 CPU 架构 ({platform.system()}/{platform.machine()})，请手动安装并配置路径')


def _get_min_runtime_version(name: str) -> Optional[Tuple[int, ...]]:
    try:
        import yt_dlp.utils._jsruntime as jr
        cls_map = {
            'deno': getattr(jr, 'DenoJsRuntime', None),
            'node': getattr(jr, 'NodeJsRuntime', None),
            'bun': getattr(jr, 'BunJsRuntime', None),
            'quickjs': getattr(jr, 'QuickJsRuntime', None),
        }
        cls = cls_map.get(name)
        min_ver = getattr(cls, 'MIN_SUPPORTED_VERSION', None) if cls is not None else None
        if isinstance(min_ver, tuple) and min_ver:
            return min_ver
    except Exception:
        pass
    return _MIN_RUNTIME_VERSIONS.get(name)


def _format_min_version(name: str) -> str:
    min_ver = _get_min_runtime_version(name)
    return '.'.join(str(x) for x in min_ver) if min_ver else 'unknown'


def _is_runtime_version_supported(name: str, version_str: str) -> bool:
    min_ver = _get_min_runtime_version(name)
    if not min_ver:
        return True
    if not version_str:
        return False
    parsed = _parse_version_tuple(version_str)
    if parsed == (0,):
        return False
    padded = parsed + (0,) * max(0, len(min_ver) - len(parsed))
    return padded[:len(min_ver)] >= min_ver


def _get_deno_release_asset() -> str:
    sys_name = platform.system().lower()
    arch = _normalize_supported_arch()
    if sys_name == 'windows':
        return f'deno-{arch}-pc-windows-msvc.zip'
    if sys_name == 'darwin':
        return f'deno-{arch}-apple-darwin.zip'
    if sys_name == 'linux':
        return f'deno-{arch}-unknown-linux-gnu.zip'
    raise RuntimeError(f'暂不支持自动下载当前平台 Deno: {sys_name}/{arch}')


def _ensure_managed_deno(cfg: Optional[Dict[str, Any]] = None, tools_dir: Optional[Path] = None) -> RuntimeInfo:
    global _deno_download_backoff
    deno_dir = get_tools_dir(tools_dir) / 'deno'
    exe_name = 'deno.exe' if platform.system() == 'Windows' else 'deno'
    deno_bin = deno_dir / exe_name
    if deno_bin.is_file():
        ver = _probe_binary_version(str(deno_bin))
        if ver and _is_runtime_version_supported('deno', ver):
            return RuntimeInfo(name='deno', path=str(deno_bin.resolve()), version=ver, source='managed', downloaded=False)
        logger.warning(f'[YouTube工具] 本地缓存的 Deno 校验失败或版本过低 ({ver!r})，将重新下载')

    proxy = _get_effective_proxy(cfg)
    mirror = _get_effective_mirror(cfg)
    cfg_key = (proxy, mirror)
    if _deno_download_backoff is not None:
        failed_at, failed_key, reason = _deno_download_backoff
        if failed_key == cfg_key and (time.monotonic() - failed_at) < _DENO_DOWNLOAD_BACKOFF_SECONDS:
            raise RuntimeError(f'上次自动下载 Deno 失败，冷却退避中（稍后重试）: {reason}')

    asset = _sanitize_filename(_get_deno_release_asset())
    raw_url = DENO_LATEST_DOWNLOAD_TEMPLATE.format(asset=asset)
    download_url = _normalize_mirror_url(raw_url, mirror)
    checksum_url = f'{raw_url}.sha256sum'

    deno_dir.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = Path(tempfile.mkdtemp(prefix='.deno-staging-', dir=str(deno_dir.parent)))
    dl_dir = Path(tempfile.mkdtemp(prefix='.deno-dl-', dir=str(deno_dir.parent)))
    try:
        logger.info(f'[YouTube工具] 未检测到系统 deno，正在下载 Deno ({asset}) 至 {deno_dir} ...')
        expected_sha256 = _fetch_sha256_checksum(checksum_url, proxy=proxy, mirror=mirror)
        if not expected_sha256:
            raise RuntimeError(f'无法获取 Deno 官方 SHA256 校验文件 ({asset}.sha256sum)，已中止下载以保证完整性')
        zip_path = _download_file(
            download_url,
            dl_dir / asset,
            proxy=proxy,
            expected_sha256=expected_sha256,
            timeout=180,
        )
        _safe_extract_zip(zip_path, staging_dir)
        extracted_bin = staging_dir / exe_name
        if not extracted_bin.is_file():
            matches = list(staging_dir.rglob(exe_name))
            if not matches:
                raise RuntimeError(f'Deno 压缩包中未找到 {exe_name}')
            shutil.move(str(matches[0]), str(extracted_bin))
        _make_executable(extracted_bin)
        ver = _probe_binary_version(str(extracted_bin))
        if not ver:
            raise RuntimeError(f'下载的 Deno 无法执行或版本探测失败: {extracted_bin}')
        _write_manifest(
            staging_dir / 'manifest.json',
            {
                'asset': asset,
                'sha256': expected_sha256,
                'version': ver,
                'downloaded_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            },
        )
        _atomic_replace_dir(staging_dir, deno_dir)
        _deno_download_backoff = None
    except Exception as exc:
        _deno_download_backoff = (time.monotonic(), cfg_key, str(exc))
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(dl_dir, ignore_errors=True)

    ver = _probe_binary_version(str(deno_bin))
    logger.info(f'[YouTube工具] 已下载并校验 Deno 至 {deno_bin.resolve()} ({ver or "ok"})')
    return RuntimeInfo(name='deno', path=str(deno_bin.resolve()), version=ver, source='managed', downloaded=True)


def ensure_js_runtime(
    cfg: Optional[Dict[str, Any]] = None,
    tools_dir: Optional[Path] = None,
) -> Optional[RuntimeInfo]:
    cfg = cfg or {}
    mode = str(cfg.get('youtube_ejs_runtime') or 'auto').strip().lower()
    if mode == 'none':
        return None

    custom_path = str(cfg.get('youtube_js_runtime_path') or '').strip()
    if custom_path:
        kind = _detect_runtime_kind_from_path(custom_path)
        if not kind:
            logger.warning(
                f'[YouTube工具] 自定义 JS 运行时路径文件名不受支持（仅允许 deno/node/bun/qjs/quickjs）: {custom_path}，将回退到自动检测'
            )
        elif os.path.isfile(custom_path):
            resolved_custom = str(Path(custom_path).resolve())
            ver = _probe_binary_version(resolved_custom)
            if not _is_runtime_version_supported(kind, ver):
                logger.warning(
                    f'[YouTube工具] 自定义 {kind} 版本过低 ({ver})，yt-dlp-ejs 要求最低版本 {_get_min_runtime_version(kind)}，将尝试继续使用'
                )
            return RuntimeInfo(name=kind, path=resolved_custom, version=ver, source='custom', downloaded=False)
        else:
            logger.warning(f'[YouTube工具] 自定义 JS 运行时路径不存在: {custom_path}，将回退到自动检测')

    with _tools_lock:
        if mode == 'node':
            for candidate in ('node', 'bun'):
                found = _find_system_binary(candidate)
                if found:
                    ver = _probe_binary_version(found)
                    if not _is_runtime_version_supported(candidate, ver):
                        logger.warning(
                            f'[YouTube工具] 检测到系统 {candidate} 版本过低 ({ver})，低于 yt-dlp-ejs 最低要求 {_MIN_RUNTIME_VERSIONS[candidate]}，跳过该运行时'
                        )
                        continue
                    return RuntimeInfo(name=candidate, path=found, version=ver, source='system', downloaded=False)
            logger.warning(
                f'[YouTube工具] 已选择 Node.js / Bun 模式，但未在系统环境中检测到满足最低版本要求的 '
                f'node (>={_format_min_version("node")}) 或 bun (>={_format_min_version("bun")})；'
                '请升级 Node.js/Bun、手动指定路径，或改用 auto/deno 自动下载单文件 Deno。'
            )
            return None

        if mode == 'auto':
            for candidate in ('deno', 'node', 'bun'):
                found = _find_system_binary(candidate)
                if found:
                    ver = _probe_binary_version(found)
                    if not _is_runtime_version_supported(candidate, ver):
                        logger.info(
                            f'[YouTube工具] 系统 {candidate} 版本过低 ({ver})，低于 yt-dlp-ejs 最低要求 {_MIN_RUNTIME_VERSIONS[candidate]}，继续检测下一个运行时'
                        )
                        continue
                    return RuntimeInfo(name=candidate, path=found, version=ver, source='system', downloaded=False)
            return _ensure_managed_deno(cfg, tools_dir)

        if mode == 'deno':
            found = _find_system_binary('deno')
            if found:
                ver = _probe_binary_version(found)
                if _is_runtime_version_supported('deno', ver):
                    return RuntimeInfo(name='deno', path=found, version=ver, source='system', downloaded=False)
                logger.info(
                    f'[YouTube工具] 系统 deno 版本过低 ({ver})，低于最低要求 {_MIN_RUNTIME_VERSIONS["deno"]}，改用托管版 Deno'
                )
            return _ensure_managed_deno(cfg, tools_dir)

        logger.warning(f'[YouTube工具] 未知的 youtube_ejs_runtime 配置: {mode}，跳过 JS 运行时注入')
        return None


# ---------------------------------------------------------------------------
# PO Token provider management (bgutil-rs / bgutil-deno / external)
# ---------------------------------------------------------------------------

def _normalize_pot_server_url(raw_url: Optional[str]) -> str:
    val = (raw_url or '').strip()
    if not val:
        return DEFAULT_POT_SERVER_URL
    if '://' not in val:
        val = f'http://{val}'
    parsed = urllib.parse.urlparse(val)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname:
        raise ValueError(f'PO Token 服务地址格式无效: {raw_url}')
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f'PO Token 服务地址端口号无效: {raw_url}') from exc
    if port == 0:
        raise ValueError(f'PO Token 服务地址端口号无效: {raw_url}')
    return val.rstrip('/')


def _parse_host_port(base_url: str) -> Tuple[str, int]:
    parsed = urllib.parse.urlparse(base_url)
    host = parsed.hostname or '127.0.0.1'
    port = parsed.port or (443 if parsed.scheme == 'https' else 4416)
    return host, port


def _get_client_base_url(base_url: str) -> str:
    """When server binds 0.0.0.0, yt-dlp and health checks should connect via 127.0.0.1."""
    parsed = urllib.parse.urlparse(base_url)
    if parsed.hostname == '0.0.0.0':
        port = parsed.port or (443 if parsed.scheme == 'https' else 4416)
        return f'{parsed.scheme}://127.0.0.1:{port}'
    return base_url


def _ping_pot_server(base_url: str, timeout: float = 2.0) -> Tuple[bool, str]:
    connect_url = _get_client_base_url(base_url)
    url = connect_url.rstrip('/') + '/ping'
    try:
        with requests.Session() as session:
            # Always bypass environment proxies for PO Token health checks (consistent with bgutil plugin proxies={'all': None})
            session.trust_env = False
            resp = session.get(url, timeout=timeout)
            if resp.status_code == 200:
                try:
                    data = resp.json()
                    return True, str(data.get('version') or 'ok')
                except Exception:
                    return True, 'ok'
    except Exception:
        pass
    return False, ''


def _wait_for_pot_server(base_url: str, proc: subprocess.Popen, timeout: float = 20.0) -> Tuple[bool, str]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False, ''
        ok, ver = _ping_pot_server(base_url, timeout=1.5)
        if ok:
            return True, ver
        time.sleep(0.5)
    return False, ''


def _terminate_proc(proc: subprocess.Popen) -> None:
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    pass
    except Exception:
        pass


def _stop_managed_processes(keep_provider: Optional[str] = None, keep_url: Optional[str] = None) -> None:
    to_stop: List[subprocess.Popen] = []
    with _managed_procs_lock:
        for key, (url, proc) in list(_managed_processes.items()):
            if keep_provider is not None and key == keep_provider and url == keep_url and proc.poll() is None:
                continue
            _managed_processes.pop(key, None)
            to_stop.append(proc)
    for proc in to_stop:
        _terminate_proc(proc)


def _cleanup_managed_processes() -> None:
    _stop_managed_processes()


atexit.register(_cleanup_managed_processes)


def _match_bgutil_rs_asset_name(assets: List[Dict[str, Any]]) -> Tuple[str, str, Optional[str]]:
    sys_name = platform.system().lower()
    arch = _normalize_supported_arch()
    arch_tokens = ('aarch64', 'arm64') if arch == 'aarch64' else ('x86_64', 'amd64')
    os_tokens = {
        'windows': ('windows', 'win'),
        'darwin': ('darwin', 'macos', 'apple'),
        'linux': ('linux',),
    }.get(sys_name, (sys_name,))

    candidates: List[Tuple[int, str, str, Optional[str]]] = []
    for asset in assets:
        name = str(asset.get('name') or '')
        lower = name.lower()
        if any(lower.endswith(ext) for ext in _EXCLUDED_BINARY_EXTENSIONS):
            continue
        if any(o in lower for o in os_tokens) and any(a in lower for a in arch_tokens):
            if sys_name == 'windows' and not (lower.endswith('.exe') or lower.endswith('.zip')):
                continue
            priority = 0 if lower.startswith('bgutil-pot-') else 1
            digest_raw = str(asset.get('digest') or '')
            sha256 = digest_raw.split(':', 1)[1].lower() if digest_raw.lower().startswith('sha256:') else None
            candidates.append((priority, name, str(asset.get('browser_download_url') or ''), sha256))

    if candidates:
        candidates.sort(key=lambda item: item[0])
        _, name, dl_url, sha256 = candidates[0]
        return _sanitize_filename(name), dl_url, sha256

    raise RuntimeError(f'bgutil-rs 最新 Release 中未找到适配 {sys_name}/{arch} 的可执行文件')


def _default_bgutil_rs_asset() -> str:
    sys_name = platform.system().lower()
    arch = _normalize_supported_arch()
    if sys_name == 'windows':
        return f'bgutil-pot-windows-{arch}.exe'
    if sys_name == 'darwin':
        return f'bgutil-pot-macos-{arch}'
    if sys_name == 'linux':
        return f'bgutil-pot-linux-{arch}'
    raise RuntimeError(f'暂不支持自动下载当前平台 bgutil-rs: {sys_name}/{arch}')


def _ensure_bgutil_rs_binary(
    cfg: Optional[Dict[str, Any]] = None,
    tools_dir: Optional[Path] = None,
) -> Tuple[Path, bool]:
    rs_dir = get_tools_dir(tools_dir) / 'bgutil-rs'
    exe_name = 'bgutil-pot.exe' if platform.system() == 'Windows' else 'bgutil-pot'
    bin_path = rs_dir / exe_name
    if bin_path.is_file():
        return bin_path.resolve(), False

    proxy = _get_effective_proxy(cfg)
    mirror = _get_effective_mirror(cfg)
    asset_name = _sanitize_filename(_default_bgutil_rs_asset())
    raw_url = BGUTIL_RS_LATEST_DOWNLOAD_TEMPLATE.format(asset=asset_name)
    tag_name = 'latest'
    expected_sha256: Optional[str] = None
    checksum_asset_url: Optional[str] = None

    try:
        with _build_requests_session(proxy) as session:
            api_resp = session.get(BGUTIL_RS_LATEST_API, timeout=20)
            if api_resp.status_code == 200:
                rel = api_resp.json()
                tag_name = str(rel.get('tag_name') or 'latest')
                assets = rel.get('assets') or []
                asset_name, api_dl_url, api_sha256 = _match_bgutil_rs_asset_name(assets)
                if api_dl_url:
                    raw_url = api_dl_url
                expected_sha256 = api_sha256
                for item in assets:
                    item_name = str(item.get('name') or '')
                    if item_name in (f'{asset_name}.sha256', f'{asset_name}.sha256sum'):
                        checksum_asset_url = str(item.get('browser_download_url') or '')
                        break
    except Exception as exc:
        logger.debug(f'[YouTube工具] 查询 bgutil-rs Release API 失败，回退默认文件名: {exc}')

    if not expected_sha256:
        expected_sha256 = _fetch_sha256_checksum(
            checksum_asset_url or f'{raw_url}.sha256',
            proxy=proxy,
            mirror=mirror,
        )
    if mirror and not expected_sha256:
        raise RuntimeError(
            f'启用 GitHub 镜像时无法获取 {asset_name} 的上游 SHA256 校验摘要，为防镜像篡改已中止下载'
        )

    asset_name = _sanitize_filename(asset_name)
    download_url = _normalize_mirror_url(raw_url, mirror)
    rs_dir.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = Path(tempfile.mkdtemp(prefix='.bgutil-rs-staging-', dir=str(rs_dir.parent)))
    dl_dir = Path(tempfile.mkdtemp(prefix='.bgutil-rs-dl-', dir=str(rs_dir.parent)))
    try:
        logger.info(
            f'[YouTube工具] 正在下载 PO Token 服务 (jim60105/bgutil-ytdlp-pot-provider-rs {tag_name}, {asset_name}) 至 {rs_dir} ...'
        )
        dl_path = _download_file(
            download_url,
            dl_dir / asset_name,
            proxy=proxy,
            expected_sha256=expected_sha256,
            timeout=180,
        )
        target_bin = staging_dir / exe_name
        lower_name = asset_name.lower()
        if lower_name.endswith('.zip'):
            _safe_extract_zip(dl_path, staging_dir)
            matches = [
                p for p in staging_dir.rglob('*')
                if p.is_file() and 'bgutil' in p.name.lower()
                and not any(p.name.lower().endswith(ext) for ext in _EXCLUDED_BINARY_EXTENSIONS)
            ]
            if not matches:
                raise RuntimeError('bgutil-rs 压缩包中未找到可执行文件')
            if matches[0].resolve() != target_bin.resolve():
                shutil.move(str(matches[0]), str(target_bin))
        elif lower_name.endswith('.tar.gz') or lower_name.endswith('.tgz') or lower_name.endswith('.tar.xz'):
            _safe_extract_tar(dl_path, staging_dir)
            matches = [
                p for p in staging_dir.rglob('*')
                if p.is_file() and 'bgutil' in p.name.lower()
                and not any(p.name.lower().endswith(ext) for ext in _EXCLUDED_BINARY_EXTENSIONS)
            ]
            if not matches:
                raise RuntimeError('bgutil-rs 归档包中未找到可执行文件')
            if matches[0].resolve() != target_bin.resolve():
                shutil.move(str(matches[0]), str(target_bin))
        else:
            shutil.move(str(dl_path), str(target_bin))

        _make_executable(target_bin)
        _write_manifest(
            staging_dir / 'manifest.json',
            {
                'provider': 'bgutil-rs',
                'tag': tag_name,
                'asset': asset_name,
                'downloaded_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            },
        )
        _atomic_replace_dir(staging_dir, rs_dir)
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(dl_dir, ignore_errors=True)

    logger.info(f'[YouTube工具] 已下载 bgutil-rs 至 {bin_path.resolve()}')
    return bin_path.resolve(), True


def _bgutil_deno_supports_host_flag(entry_ts: Path) -> bool:
    """Verify bgutil-deno server entry declares a CLI --host option (upstream >= 2.0)."""
    try:
        content = entry_ts.read_text(encoding='utf-8', errors='ignore')
    except OSError:
        return False
    stripped = re.sub(r'/\*.*?\*/', '', content, flags=re.DOTALL)
    stripped = re.sub(r'//[^\n]*', '', stripped)
    return bool(re.search(r'\.option\s*\(\s*[\'"][^\'"]*--host\b[^\'"]*[\'"]', stripped))


def _ensure_bgutil_deno_server_dir(
    deno_path: str,
    cfg: Optional[Dict[str, Any]] = None,
    tools_dir: Optional[Path] = None,
) -> Tuple[Path, bool]:
    base_dir = get_tools_dir(tools_dir) / 'bgutil-deno'
    server_dir = base_dir / 'server'
    entry_ts = server_dir / 'src' / 'main.ts'
    if entry_ts.is_file():
        if _bgutil_deno_supports_host_flag(entry_ts):
            return server_dir.resolve(), False
        logger.warning(
            f'[YouTube工具] 本地缓存的 bgutil-deno ({entry_ts}) 不支持 --host 回环绑定，将重新下载新版'
        )

    proxy = _get_effective_proxy(cfg)
    mirror = _get_effective_mirror(cfg)
    with _build_requests_session(proxy) as session:
        api_resp = session.get(BGUTIL_DENO_LATEST_API, timeout=20)
        api_resp.raise_for_status()
        rel = api_resp.json()
    tag_name = str(rel.get('tag_name') or '').strip()
    if not tag_name:
        raise RuntimeError('无法从 GitHub Release 获取 Brainicism/bgutil-ytdlp-pot-provider 正式版本标签，拒绝回退至未固定版本的 master 分支')
    encoded_tag = urllib.parse.quote(tag_name, safe='')
    raw_url = f'https://github.com/Brainicism/bgutil-ytdlp-pot-provider/archive/refs/tags/{encoded_tag}.zip'

    # GitHub tag source archives do not publish an independent SHA256 digest; fetch directly from GitHub rather than an unverified mirror
    if mirror:
        logger.info(
            '[YouTube工具] bgutil-deno 源码归档无上游 SHA256 校验值，为保证执行代码完整性已跳过 GitHub 镜像直连 GitHub 官方源下载'
        )
    download_url = raw_url
    base_dir.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = Path(tempfile.mkdtemp(prefix='.bgutil-deno-staging-', dir=str(base_dir.parent)))
    dl_dir = Path(tempfile.mkdtemp(prefix='.bgutil-deno-dl-', dir=str(base_dir.parent)))
    extract_dir = dl_dir / 'extract'
    deno_cache_dir = staging_dir / 'deno_cache'
    deno_cache_dir.mkdir(parents=True, exist_ok=True)
    try:
        logger.info(
            f'[YouTube工具] 正在下载官方 PO Token 服务 (Brainicism/bgutil-ytdlp-pot-provider {tag_name}) 至 {base_dir} ...'
        )
        zip_path = _download_file(download_url, dl_dir / 'bgutil-deno.zip', proxy=proxy, timeout=180)
        _safe_extract_zip(zip_path, extract_dir)
        server_candidates = [p for p in extract_dir.rglob('server') if p.is_dir() and (p / 'src' / 'main.ts').is_file()]
        if not server_candidates:
            raise RuntimeError('下载的 bgutil-ytdlp-pot-provider 压缩包中未找到 server/src/main.ts')
        if not _bgutil_deno_supports_host_flag(server_candidates[0] / 'src' / 'main.ts'):
            raise RuntimeError(
                f'bgutil-ytdlp-pot-provider {tag_name} 不支持 --host 回环绑定，已拒绝启动以避免暴露非回环接口'
            )
        shutil.copytree(server_candidates[0], staging_dir / 'server')

        # Pre-install deno dependencies inside isolated DENO_DIR under tools_dir
        env = os.environ.copy()
        env['DENO_DIR'] = str(deno_cache_dir.resolve())
        if proxy:
            env['HTTP_PROXY'] = proxy
            env['HTTPS_PROXY'] = proxy
            env['ALL_PROXY'] = proxy
        install_cmd = [deno_path, 'install', '--allow-scripts=npm:canvas', '--frozen']
        res = subprocess.run(
            install_cmd,
            cwd=str(staging_dir / 'server'),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=240,
            check=False,
        )
        if res.returncode != 0:
            res = subprocess.run(
                [deno_path, 'install', '--allow-scripts=npm:canvas'],
                cwd=str(staging_dir / 'server'),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=240,
                check=False,
            )
            if res.returncode != 0:
                raise RuntimeError(
                    f'bgutil-deno 依赖初始化失败 (deno install exit={res.returncode}): {(res.stdout or "")[-400:]}'
                )

        _write_manifest(
            staging_dir / 'manifest.json',
            {
                'provider': 'bgutil-deno',
                'tag': tag_name,
                'downloaded_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            },
        )
        _atomic_replace_dir(staging_dir, base_dir)
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(dl_dir, ignore_errors=True)

    logger.info(f'[YouTube工具] 已下载并初始化 Brainicism bgutil-deno 至 {server_dir.resolve()}')
    return server_dir.resolve(), True


def ensure_pot_provider(
    cfg: Optional[Dict[str, Any]] = None,
    tools_dir: Optional[Path] = None,
) -> PotServiceInfo:
    cfg = cfg or {}
    provider = str(cfg.get('youtube_pot_provider') or 'none').strip().lower()

    if provider == 'none':
        with _tools_lock:
            _stop_managed_processes()
        return PotServiceInfo(provider='none', base_url=None, available=False)

    try:
        base_url = _normalize_pot_server_url(cfg.get('youtube_pot_server_url'))
    except ValueError as exc:
        with _tools_lock:
            _stop_managed_processes()
        return PotServiceInfo(provider=provider, base_url=None, available=False, error=str(exc))

    client_url = _get_client_base_url(base_url)

    if provider == 'external':
        with _tools_lock:
            _stop_managed_processes()
        ok, ver = _ping_pot_server(base_url, timeout=3.0)
        return PotServiceInfo(
            provider='external',
            base_url=client_url,
            available=ok,
            version=ver,
            reused=ok,
            error='' if ok else f'无法连接到外部 PO Token 服务 {client_url}/ping',
        )

    if provider not in ('bgutil-rs', 'bgutil-deno'):
        with _tools_lock:
            _stop_managed_processes()
        return PotServiceInfo(
            provider=provider,
            base_url=None,
            available=False,
            error=f'未知的 youtube_pot_provider 配置: {provider}',
        )

    parsed_managed = urllib.parse.urlparse(base_url)
    if parsed_managed.scheme != 'http':
        with _tools_lock:
            _stop_managed_processes()
        return PotServiceInfo(
            provider=provider,
            base_url=None,
            available=False,
            error='本地托管 PO Token 服务仅支持 http:// 明文回环地址；如需使用 https:// 请改选 external 模式',
        )

    host, port = _parse_host_port(base_url)
    if host not in _MANAGED_LOOPBACK_HOSTS:
        with _tools_lock:
            _stop_managed_processes()
        return PotServiceInfo(
            provider=provider,
            base_url=None,
            available=False,
            error=f'本地托管 PO Token 服务仅允许绑定本机回环地址 (127.0.0.1 / localhost / ::1)，禁止绑定 {host}；如需连接远程服务请改选 external 模式',
        )

    # Normalize effective bound port into base_url/client_url so health checks and yt-dlp target the actual port (e.g. :4416)
    formatted_host = f'[{host}]' if ':' in host else host
    base_url = f'http://{formatted_host}:{port}'
    client_url = _get_client_base_url(base_url)

    with _tools_lock:
        # Stop any managed process that doesn't match the requested (provider, base_url)
        _stop_managed_processes(keep_provider=provider, keep_url=base_url)

        ok, ver = _ping_pot_server(base_url, timeout=1.5)
        with _managed_procs_lock:
            existing_entry = _managed_processes.get(provider)
        if ok:
            pid = None
            if existing_entry and existing_entry[1].poll() is None:
                pid = existing_entry[1].pid
            return PotServiceInfo(
                provider=provider,
                base_url=client_url,
                available=True,
                version=ver,
                pid=pid,
                reused=True,
            )

        # Previous managed process is unresponsive or dead; stop and remove it before respawning
        if existing_entry is not None:
            _stop_managed_processes()

        downloaded = False
        proc: Optional[subprocess.Popen] = None
        try:
            env = os.environ.copy()
            if provider == 'bgutil-rs':
                bin_path, downloaded = _ensure_bgutil_rs_binary(cfg, tools_dir)
                cmd = [str(bin_path), 'server', '--host', host, '--port', str(port)]
                cwd = str(bin_path.parent)
                log_path = bin_path.parent / 'server.log'
            else:
                # Only keep custom path if it is actually deno; never pass node/bun/qjs to bgutil-deno
                custom_path = str(cfg.get('youtube_js_runtime_path') or '').strip()
                deno_custom = custom_path if _detect_runtime_kind_from_path(custom_path) == 'deno' else ''
                deno_cfg = {**cfg, 'youtube_ejs_runtime': 'deno', 'youtube_js_runtime_path': deno_custom}
                deno_info = ensure_js_runtime(deno_cfg, tools_dir)
                if not deno_info:
                    raise RuntimeError('bgutil-deno 需要 Deno 运行时，但未能获取可用 Deno')
                server_dir, downloaded = _ensure_bgutil_deno_server_dir(deno_info.path, cfg, tools_dir)
                deno_cache_dir = server_dir.parent / 'deno_cache'
                deno_cache_dir.mkdir(parents=True, exist_ok=True)
                env['DENO_DIR'] = str(deno_cache_dir.resolve())
                # Explicitly bind loopback host (upstream >= 2.0 supports -H/--host)
                cmd = [deno_info.path, 'run', '-A', 'src/main.ts', '--host', host, '--port', str(port)]
                cwd = str(server_dir)
                log_path = server_dir.parent / 'server.log'

            proxy = _get_effective_proxy(cfg)
            if proxy:
                env['HTTP_PROXY'] = proxy
                env['HTTPS_PROXY'] = proxy
                env['ALL_PROXY'] = proxy

            creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if platform.system() == 'Windows' else 0
            # Close log file handle in parent immediately after Popen inherits fd
            with open(log_path, 'a', encoding='utf-8') as log_handle:
                proc = subprocess.Popen(
                    cmd,
                    cwd=cwd,
                    env=env,
                    stdout=log_handle,
                    stderr=subprocess.STDOUT,
                    creationflags=creationflags,
                )
            # Register immediately so restart/shutdown cleanup can terminate the child during readiness wait
            with _managed_procs_lock:
                _managed_processes[provider] = (base_url, proc)

            ready, ver = _wait_for_pot_server(base_url, proc, timeout=20.0)
            with _managed_procs_lock:
                still_registered = _managed_processes.get(provider) == (base_url, proc)
            if ready and still_registered:
                logger.info(
                    f'[YouTube工具] 已启动 PO Token 服务 ({provider}, PID={proc.pid}, version={ver}): {client_url}'
                )
                return PotServiceInfo(
                    provider=provider,
                    base_url=client_url,
                    available=True,
                    version=ver,
                    pid=proc.pid,
                    downloaded=downloaded,
                    started=True,
                )
            with _managed_procs_lock:
                if _managed_processes.get(provider) == (base_url, proc):
                    _managed_processes.pop(provider, None)
            _terminate_proc(proc)
            proc = None
            raise RuntimeError(f'{provider} 启动超时或提前退出，请查看日志: {log_path}')
        except Exception as exc:
            if proc is not None:
                with _managed_procs_lock:
                    if _managed_processes.get(provider) == (base_url, proc):
                        _managed_processes.pop(provider, None)
                _terminate_proc(proc)
            logger.error(f'[YouTube工具] 启动 PO Token 服务 ({provider}) 失败: {exc}')
            return PotServiceInfo(
                provider=provider,
                base_url=client_url,
                available=False,
                downloaded=downloaded,
                error=str(exc),
            )


# ---------------------------------------------------------------------------
# Unified ydl_opts builder + transparent logging
# ---------------------------------------------------------------------------

def build_youtube_ydl_opts(
    base_opts: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
    for_download: bool = False,
    tools_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    global _last_logged_signature

    opts = dict(base_opts)
    cfg = cfg or {}
    yt_state = activate_yt_dlp_override(tools_dir)

    runtime_info: Optional[RuntimeInfo] = None
    runtime_error = ''
    try:
        runtime_info = ensure_js_runtime(cfg, tools_dir)
    except Exception as exc:
        runtime_error = str(exc)
        logger.error(f'[YouTube工具] 准备 JS 挑战运行时失败，将降级继续: {exc}')

    ejs_mode = str(cfg.get('youtube_ejs_runtime') or 'auto').strip().lower()
    if ejs_mode == 'none':
        opts['js_runtimes'] = {}
    elif runtime_info is not None:
        opts['js_runtimes'] = {runtime_info.name: {'path': runtime_info.path}}

    raw_remote = cfg.get('youtube_ejs_remote_components')
    remote_enabled = True if raw_remote is None else bool(raw_remote)
    if remote_enabled:
        opts['remote_components'] = ['ejs:github']
    else:
        opts['remote_components'] = []

    pot_info = ensure_pot_provider(cfg, tools_dir)
    extractor_args: Dict[str, Dict[str, List[str]]] = {}
    if isinstance(opts.get('extractor_args'), dict):
        for k, v in opts['extractor_args'].items():
            extractor_args[k] = dict(v) if isinstance(v, dict) else v

    if pot_info.provider == 'none':
        yt_args = dict(extractor_args.get('youtube') or {})
        yt_args['fetch_pot'] = ['never']
        extractor_args['youtube'] = yt_args
    elif pot_info.available and pot_info.base_url:
        bg_args = dict(extractor_args.get('youtubepot-bgutilhttp') or {})
        bg_args['base_url'] = [pot_info.base_url]
        extractor_args['youtubepot-bgutilhttp'] = bg_args
    else:
        # Prevent installed bgutil plugin from falling back to its default http://127.0.0.1:4416
        yt_args = dict(extractor_args.get('youtube') or {})
        yt_args['fetch_pot'] = ['never']
        extractor_args['youtube'] = yt_args
        if pot_info.error:
            logger.warning(f'[YouTube工具] PO Token 服务不可用，本次降级继续执行: {pot_info.error}')

    if extractor_args:
        opts['extractor_args'] = extractor_args

    yt_ver_desc = (
        f'yt-dlp {yt_state["current_version"]}'
        + (
            f' (本地更新版, ejs {yt_state["current_ejs_version"]})'
            if yt_state['source'] == 'override'
            else f' (内置, ejs {yt_state["current_ejs_version"] or "auto"})'
        )
    )
    if ejs_mode == 'none':
        js_desc = 'JS挑战: 已关闭'
    elif runtime_info is not None:
        src_map = {'custom': '自定义路径', 'system': '复用系统环境', 'managed': '自动下载托管'}
        js_desc = f'JS挑战: {runtime_info.name} ({src_map.get(runtime_info.source, runtime_info.source)}: {runtime_info.path})'
    else:
        js_desc = f'JS挑战: 未就绪({runtime_error or "未检测到运行时"})'

    if pot_info.provider == 'none':
        pot_desc = 'PO Token: 未启用'
    elif pot_info.available:
        state_tag = '已下载并启动' if pot_info.downloaded else ('已启动' if pot_info.started else '已复用连接')
        pot_desc = f'PO Token: {pot_info.provider} ({state_tag}, {pot_info.base_url})'
    else:
        pot_desc = f'PO Token: {pot_info.provider} (不可用: {pot_info.error})'

    summary = f'[YouTube工具] {yt_ver_desc} | {js_desc} | 远程EJS脚本: {"开启(ejs:github)" if remote_enabled else "关闭"} | {pot_desc}'
    changed = summary != _last_logged_signature
    if for_download or changed or (runtime_info and runtime_info.downloaded) or pot_info.downloaded or pot_info.started:
        logger.info(summary)
        _last_logged_signature = summary
    else:
        logger.debug(summary)

    return opts


def get_youtube_tools_status(
    cfg: Optional[Dict[str, Any]] = None,
    tools_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Return local YouTube tools status without triggering network downloads."""
    state = activate_yt_dlp_override(tools_dir)
    base = get_tools_dir(tools_dir)
    detected_runtimes: Dict[str, Dict[str, str]] = {}
    for candidate in ('deno', 'node', 'bun'):
        found = _find_system_binary(candidate)
        if found:
            detected_runtimes[candidate] = {
                'path': found,
                'version': _probe_binary_version(found),
                'source': 'system',
            }

    exe_ext = '.exe' if platform.system() == 'Windows' else ''
    managed_deno = base / 'deno' / f'deno{exe_ext}'
    managed_rs = base / 'bgutil-rs' / f'bgutil-pot{exe_ext}'
    managed_bgutil_deno = base / 'bgutil-deno' / 'server' / 'src' / 'main.ts'
    return {
        **state,
        'tools_dir': str(base),
        'detected_system_runtimes': detected_runtimes,
        'managed_downloads': {
            'deno': managed_deno.is_file(),
            'bgutil_rs': managed_rs.is_file(),
            'bgutil_deno': managed_bgutil_deno.is_file(),
        },
        'deferred_update_error': _last_deferred_update_error,
    }
