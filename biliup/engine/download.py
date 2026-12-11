import asyncio
import collections
import errno
import inspect
import itertools
import json
import logging
import math
import os
import queue
import re
import signal
import sqlite3
import subprocess
import threading
import time
import shutil
import copy
from abc import ABC, abstractmethod
from typing import AsyncGenerator, Dict, List, Callable, Optional, Tuple
from urllib.parse import urlparse, urljoin
from datetime import datetime, timedelta, timezone

import psutil
import requests
from requests.utils import DEFAULT_ACCEPT_ENCODING, parse_header_links
import httpx
from httpx import HTTPStatusError

from biliup.common.tools import NamedLock, get_file_birth_timestamp, _build_pdeathsig_preexec_fn
from biliup.common.util import client, loop, check_timerange
from biliup.database.db import add_stream_info, SessionLocal, get_stream_info, update_cover_path, update_room_title, update_file_list
from biliup.plugins import random_user_agent
import stream_gears
from PIL import Image

from biliup.config import config
from biliup.Danmaku import IDanmakuClient
from biliup.plugins.bili_webup_sync import BiliWebAsync
from biliup.uploader import fmt_title_and_desc

from .sync_downloader import SyncDownloader
from biliup.app import context
logger = logging.getLogger('biliup')

_MESIO_MEDIA_EXTENSIONS = ('.flv', '.ts', '.mp4', '.mkv', '.webm')
_MESIO_CLOSED_SEGMENT_RE = re.compile(r'Closed segment path=(.+?)(?:\s+(?:tags|items|duration_secs|index|input)=|$)')
_MESIO_SEG_INDEX_RE = re.compile(r'seg_(\d+)')
_MESIO_POLL_INTERVAL = 2.0
_ANSI_ESCAPE_RE = re.compile(r'\x1b\[[0-9;?]*[ -/]*[@-~]')
_MESIO_LOG_FILE = 'mesio.log'
_MESIO_LOG_MAX_BYTES = 20 * 1024 * 1024
_MESIO_LOG_LOCK = threading.Lock()

# 最小有效媒体体积阈值（字节），低于此值且非正常退出/磁盘满时视为无效残片并直接清理
MIN_VALID_MEDIA_BYTES = 1024
# 触发磁盘写满保护后的全局冷却时长（秒），防止外层检播器几秒后立即重录顶死磁盘
DISK_FULL_COOLDOWN_SECONDS = 120.0
# Linux / POSIX 单文件名硬上限 255 字节；主体保留后缀余量上限 200 字节
MAX_FILENAME_BYTES = 255
MAX_FILENAME_BODY_BYTES = 200

_DISK_FULL_ERRNOS = frozenset(
    err for err in (getattr(errno, 'ENOSPC', None), getattr(errno, 'EFBIG', None)) if err is not None
)
_DISK_FULL_KEYWORDS = (
    'no space left on device',
    'file too large',
    'enospc',
    'efbig',
    'there is not enough space on the disk',
    'disk full',
    'database or disk is full',
)
_disk_full_lock = threading.Lock()
_disk_full_cooldown_until = 0.0
_disk_full_last_log_ts = 0.0

_CONTROL_CHARS_RE = re.compile(r"[\r\n\t\x00-\x1f\x7f\u2028\u2029]+")
_INVALID_FILENAME_CHARS_RE = re.compile(r"(?u)[^-\w.%{}\[\]【】「」（）・°、。+ ]")
_MULTI_SPACES_RE = re.compile(r" {2,}")
_TRAILING_DATETIME_RE = re.compile(
    r"((?:19|20)\d{2})[-._](\d{2})[-._](\d{2})[T _-](\d{2})[._:-](\d{2})[._:-](\d{2})"
)
_STRFTIME_DATETIME_RE = re.compile(
    r"%Y[-._]%m[-._]%d[T _-]%H[._:-]%M[._:-]%S|%Y[-._]%m[-._]%d|%Y"
)
_MISSING = object()


def clear_disk_full_cooldown() -> None:
    """清理磁盘写满保护冷却状态（主要供测试隔离使用）。"""
    global _disk_full_cooldown_until, _disk_full_last_log_ts
    with _disk_full_lock:
        _disk_full_cooldown_until = 0.0
        _disk_full_last_log_ts = 0.0


def _trigger_disk_full_cooldown() -> float:
    """写入磁盘写满全局冷却截止时间，避免外层轮询立刻再次开录。"""
    global _disk_full_cooldown_until
    raw_cd = config.get('disk_full_cooldown_seconds', DISK_FULL_COOLDOWN_SECONDS)
    try:
        cooldown_sec = DISK_FULL_COOLDOWN_SECONDS if raw_cd in (None, '') else max(0.0, float(raw_cd))
    except (ValueError, TypeError):
        cooldown_sec = DISK_FULL_COOLDOWN_SECONDS
    now = time.monotonic()
    deadline = now + cooldown_sec
    with _disk_full_lock:
        if deadline > _disk_full_cooldown_until:
            _disk_full_cooldown_until = deadline
        return _disk_full_cooldown_until


def _get_disk_full_cooldown_remaining() -> float:
    with _disk_full_lock:
        remaining = _disk_full_cooldown_until - time.monotonic()
    return remaining if remaining > 0 else 0.0


def _is_disk_full_error(err_or_msg) -> bool:
    """统一识别日志文本、OSError 与 SQLite/SQLAlchemy 异常中的磁盘写满 / 文件大小超限错误。"""
    if err_or_msg is None:
        return False
    sqlite_full_code = getattr(sqlite3, 'SQLITE_FULL', 13)
    if isinstance(err_or_msg, BaseException):
        seen = set()
        stack = [err_or_msg]
        while stack:
            cur = stack.pop()
            if id(cur) in seen:
                continue
            seen.add(id(cur))
            if isinstance(cur, OSError):
                if cur.errno in _DISK_FULL_ERRNOS:
                    return True
                if os.name == 'nt' and getattr(cur, 'winerror', None) == 112:
                    return True
            if getattr(cur, 'sqlite_errorcode', None) == sqlite_full_code:
                return True
            msg = str(cur).lower()
            if any(kw in msg for kw in _DISK_FULL_KEYWORDS):
                return True
            orig = getattr(cur, 'orig', None)
            if isinstance(orig, BaseException):
                stack.append(orig)
            if cur.__cause__ is not None:
                stack.append(cur.__cause__)
            if cur.__context__ is not None:
                stack.append(cur.__context__)
        return False
    text = str(err_or_msg).lower()
    return any(kw in text for kw in _DISK_FULL_KEYWORDS)


def _sanitize_filename_chars(text: str, strip_edges: bool = True) -> str:
    s = _CONTROL_CHARS_RE.sub(" ", str(text))
    s = _INVALID_FILENAME_CHARS_RE.sub("", s)
    s = _MULTI_SPACES_RE.sub(" ", s)
    if strip_edges:
        s = s.strip().rstrip(".").strip()
    return s


def _truncate_utf8_bytes(text: str, max_bytes: int, preserve_percent_pairs: bool = False) -> str:
    """按 UTF-8 字节上限安全截断字符串，绝不在多字节字符中间切断；模板模式下避免残余孤立 %。"""
    if max_bytes <= 0 or not text:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    truncated = encoded[:max_bytes].decode("utf-8", errors="ignore")
    if preserve_percent_pairs and truncated:
        trailing_percents = len(truncated) - len(truncated.rstrip("%"))
        if trailing_percents % 2 == 1:
            truncated = truncated[:-1]
    return truncated


def _find_last_timestamp_span(text: str, include_strftime: bool = False) -> Optional[Tuple[int, int]]:
    matches = list(_TRAILING_DATETIME_RE.finditer(text))
    if matches:
        last = matches[-1]
        return last.start(), last.end()
    if include_strftime:
        for m in reversed(list(_STRFTIME_DATETIME_RE.finditer(text))):
            prefix = text[:m.start()]
            preceding_percents = len(prefix) - len(prefix.rstrip("%"))
            if preceding_percents % 2 == 0:
                return m.start(), m.end()
    return None


def _truncate_preserving_timestamp_and_tail(
    body: str,
    max_bytes: int,
    tail: str = "",
    preserve_percent_pairs: bool = False,
) -> str:
    """在控制总 UTF-8 字节不超限的前提下，优先保留尾部时间戳与去重后缀。"""
    tail_bytes = len(tail.encode("utf-8"))
    budget = max(0, max_bytes - tail_bytes)
    if len(body.encode("utf-8")) <= budget:
        return f"{body}{tail}"
    if budget == 0:
        return _truncate_utf8_bytes(tail, max_bytes, preserve_percent_pairs=False)

    span = _find_last_timestamp_span(body, include_strftime=preserve_percent_pairs)
    if span is not None:
        start, end = span
        prefix = body[:start]
        ts_str = body[start:end]
        after_ts = body[end:]
        ts_bytes = len(ts_str.encode("utf-8"))
        after_bytes = len(after_ts.encode("utf-8"))
        if ts_bytes <= budget:
            if ts_bytes + after_bytes <= budget:
                kept_prefix = _truncate_utf8_bytes(
                    prefix,
                    budget - ts_bytes - after_bytes,
                    preserve_percent_pairs=preserve_percent_pairs,
                )
                result_body = f"{kept_prefix}{ts_str}{after_ts}"
            else:
                prefix_bytes = len(prefix.encode("utf-8"))
                if prefix_bytes <= budget - ts_bytes:
                    kept_after = _truncate_utf8_bytes(
                        after_ts,
                        budget - ts_bytes - prefix_bytes,
                        preserve_percent_pairs=preserve_percent_pairs,
                    )
                    result_body = f"{prefix}{ts_str}{kept_after}"
                else:
                    kept_prefix = _truncate_utf8_bytes(
                        prefix,
                        budget - ts_bytes,
                        preserve_percent_pairs=preserve_percent_pairs,
                    )
                    result_body = f"{kept_prefix}{ts_str}"
            if not preserve_percent_pairs:
                result_body = result_body.strip().rstrip(".").strip()
            return f"{result_body}{tail}"

    truncated = _truncate_utf8_bytes(body, budget, preserve_percent_pairs=preserve_percent_pairs)
    if not preserve_percent_pairs:
        truncated = truncated.strip().rstrip(".").strip()
    return f"{truncated}{tail}"


def _estimate_strftime_rendered(tmpl: str) -> str:
    """在不调用 time.strftime 的前提下估算模板展开长度，兼容仅测试/自定义 strftime 桩与精确字节预算。"""
    def _repl(match):
        token = match.group(0)
        if token == '%%':
            return '%'
        if token == '%Y':
            return '2026'
        if token in ('%m', '%d', '%H', '%M', '%S', '%y', '%I', '%U', '%W'):
            return '00'
        if token == '%j':
            return '366'
        if token in ('%B', '%A'):
            return 'Wednesday'
        if token in ('%b', '%a'):
            return 'Wed'
        if token == '%p':
            return 'AM'
        if token == '%F':
            return '2026-01-01'
        if token == '%T':
            return '00:00:00'
        return token + '00'

    return re.sub(r'%%|%[A-Za-z]', _repl, tmpl)


def _safe_strftime_value(tmpl: str, tm: time.struct_time) -> str:
    return time.strftime(tmpl.encode("unicode-escape").decode(), tm).encode().decode("unicode-escape")


def _fit_title_to_byte_budget(clean_title: str, budget_rendered: int, budget_template: int) -> str:
    if budget_rendered <= 0 or budget_template <= 0 or not clean_title:
        return ""
    if (
        len(clean_title.encode("utf-8")) <= budget_rendered
        and len(clean_title.replace("%", "%%").encode("utf-8")) <= budget_template
    ):
        return clean_title
    candidate = _truncate_utf8_bytes(clean_title, budget_rendered)
    while candidate and len(candidate.replace("%", "%%").encode("utf-8")) > budget_template:
        candidate = candidate[:-1]
    return candidate.strip().rstrip(".").strip()

# 模块级活跃下载会话注册表（严禁放入 event_manager.context 或 config，避免 /v1/status JSON 序列化异常）
_active_downloads_lock = threading.Lock()
_active_downloads: Dict[str, 'DownloadBase'] = {}
_downloads_shutting_down: bool = False
_url_invalidation_gen: Dict[str, int] = {}


def reset_download_shutdown() -> None:
    """复位全局下载停机标记与 URL 失效代际（程序启动与测试隔离使用）。"""
    global _downloads_shutting_down
    with _active_downloads_lock:
        _downloads_shutting_down = False
        _url_invalidation_gen.clear()


def get_url_generation(url: str) -> int:
    if not url:
        return 0
    with _active_downloads_lock:
        return _url_invalidation_gen.get(url, 0)


def invalidate_download_url(url: str) -> int:
    if not url:
        return 0
    with _active_downloads_lock:
        new_gen = _url_invalidation_gen.get(url, 0) + 1
        _url_invalidation_gen[url] = new_gen
        return new_gen


def register_active_download(
    url: str,
    instance: 'DownloadBase',
    expected_gen: Optional[int] = None,
) -> bool:
    if not url or instance is None:
        return False
    with _active_downloads_lock:
        if _downloads_shutting_down or (
            expected_gen is not None and _url_invalidation_gen.get(url, 0) != expected_gen
        ):
            instance._stop_event.set()
            return False
        _active_downloads[url] = instance
        return True


def unregister_active_download(url: str, instance: 'DownloadBase') -> None:
    if not url:
        return
    with _active_downloads_lock:
        if _active_downloads.get(url) is instance:
            _active_downloads.pop(url, None)


def stop_active_download(url: str, timeout: float = 5.0) -> bool:
    if not url:
        return False
    with _active_downloads_lock:
        instance = _active_downloads.get(url)
    if instance is None:
        return False
    instance.request_stop(timeout=timeout)
    return True


def _finish_stop_procs(procs: List, deadline: float, log_prefix: str = '') -> None:
    survivors = []
    for proc in procs:
        if proc is None:
            continue
        try:
            if hasattr(proc, 'poll') and proc.poll() is not None:
                continue
        except Exception:
            continue
        remaining = max(0.0, deadline - time.monotonic())
        timed_out = False
        if hasattr(proc, 'wait'):
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                timed_out = True
            except Exception:
                timed_out = hasattr(proc, 'poll') and proc.poll() is None
        else:
            timed_out = hasattr(proc, 'poll') and proc.poll() is None
        if timed_out or (hasattr(proc, 'poll') and proc.poll() is None):
            survivors.append(proc)

    if not survivors:
        return

    for proc in survivors:
        try:
            if hasattr(proc, 'kill'):
                proc.kill()
        except Exception:
            logger.debug(f"{log_prefix}强制结束子进程失败", exc_info=True)

    reap_deadline = time.monotonic() + 2.0
    for proc in survivors:
        if not hasattr(proc, 'wait'):
            continue
        try:
            if hasattr(proc, 'poll') and proc.poll() is not None:
                continue
        except Exception:
            pass
        reap_remaining = max(0.0, reap_deadline - time.monotonic())
        try:
            proc.wait(timeout=reap_remaining)
        except Exception:
            logger.debug(f"{log_prefix}回收已强杀子进程失败", exc_info=True)


def stop_all_active_downloads(timeout: float = 5.0, *, mark_shutdown: bool = True) -> int:
    global _downloads_shutting_down
    with _active_downloads_lock:
        if mark_shutdown:
            _downloads_shutting_down = True
        instances = list(_active_downloads.values())
    if not instances:
        return 0
    deadline = time.monotonic() + max(0.0, float(timeout))
    all_procs = []
    for inst in instances:
        try:
            if hasattr(inst, '_begin_stop') and hasattr(inst, '_finish_stop'):
                all_procs.extend(inst._begin_stop())
            else:
                remaining = max(0.0, deadline - time.monotonic())
                inst.request_stop(timeout=remaining)
        except Exception:
            logger.debug(f"停止活跃下载会话失败: {getattr(inst, 'url', inst)}", exc_info=True)
    if all_procs:
        _finish_stop_procs(all_procs, deadline, log_prefix='批量停录: ')
    return len(instances)


def _write_mesio_log(plugin_msg: str, line: str, log_path: str = _MESIO_LOG_FILE) -> None:
    clean_line = _ANSI_ESCAPE_RE.sub('', str(line)).rstrip('\r\n')
    if not clean_line.strip():
        return
    formatted = f"{datetime.now().isoformat(sep=' ', timespec='seconds')} {plugin_msg}[mesio]: {clean_line}\n"
    formatted_bytes = formatted.encode('utf-8')
    try:
        with _MESIO_LOG_LOCK:
            try:
                if os.path.exists(log_path):
                    existing_size = os.path.getsize(log_path)
                    if existing_size > 0 and existing_size + len(formatted_bytes) > _MESIO_LOG_MAX_BYTES:
                        os.replace(log_path, f'{log_path}.1')
            except OSError:
                pass
            with open(log_path, 'ab') as f:
                f.write(formatted_bytes)
    except OSError as e:
        logger.debug(f"{plugin_msg}: 写入 {log_path} 失败: {e}")


def _parse_duration_to_seconds(duration_str: Optional[str]) -> Optional[int]:
    if not duration_str or not isinstance(duration_str, str):
        return None
    parts = duration_str.strip().split(':')
    if len(parts) != 3 or any(not (part.isascii() and part.isdigit()) for part in parts):
        return None
    hours, minutes, seconds = int(parts[0]), int(parts[1]), int(parts[2])
    if minutes >= 60 or seconds >= 60:
        return None
    total_seconds = hours * 3600 + minutes * 60 + seconds
    return total_seconds if total_seconds > 0 else None


def _parse_recheck_duration_seconds(duration_str: Optional[str]) -> Optional[int]:
    parsed = _parse_duration_to_seconds(duration_str)
    if parsed is not None:
        return parsed
    if isinstance(duration_str, (int, float)) and not isinstance(duration_str, bool):
        sec = int(duration_str)
        return sec if sec > 0 else None
    if isinstance(duration_str, str):
        stripped = duration_str.strip()
        if stripped.isascii() and stripped.isdigit():
            sec = int(stripped)
            return sec if sec > 0 else None
    return None


def _resolve_mesio_binary(mesio_path: Optional[str]) -> Optional[str]:
    if isinstance(mesio_path, str):
        candidate = mesio_path.strip()
        if candidate:
            has_sep = os.sep in candidate or (os.altsep is not None and os.altsep in candidate)
            if has_sep:
                if not os.path.isfile(candidate):
                    return None
                if os.name != 'nt' and not os.access(candidate, os.X_OK):
                    logger.error(f"mesio 文件不可执行，请检查权限（如执行 chmod +x）: {candidate}")
                    return None
                return candidate
            return shutil.which(candidate)
    return shutil.which('mesio')


_HARDLINK_UNSUPPORTED_ERRNOS = {
    errno.EPERM,
    errno.EOPNOTSUPP,
    errno.EXDEV,
    errno.EMLINK,
}
if hasattr(errno, 'ENOTSUP'):
    _HARDLINK_UNSUPPORTED_ERRNOS.add(errno.ENOTSUP)


def _format_media_target(base_name: str, ext: str, target_dir: str, idx: int) -> str:
    use_cwd = not target_dir or target_dir == '.'
    dedup = '' if idx == 0 else f'_p{idx:03d}'
    norm_ext = ext if (not ext or ext.startswith('.')) else f'.{ext}'
    reserve_tail = len(dedup.encode('utf-8')) + len(norm_ext.encode('utf-8'))
    max_body = min(MAX_FILENAME_BODY_BYTES, max(1, MAX_FILENAME_BYTES - reserve_tail))
    safe_base = base_name
    if len(safe_base.encode('utf-8')) > max_body:
        safe_base = _truncate_preserving_timestamp_and_tail(safe_base, max_body).strip().rstrip('.').strip() or 'media'
    candidate = f'{safe_base}{dedup}{norm_ext}'
    if len(candidate.encode('utf-8')) > MAX_FILENAME_BYTES:
        max_body2 = max(1, MAX_FILENAME_BYTES - reserve_tail)
        safe_base = _truncate_preserving_timestamp_and_tail(safe_base, max_body2).strip().rstrip('.').strip() or 'media'
        candidate = f'{safe_base}{dedup}{norm_ext}'
    return candidate if use_cwd else os.path.join(target_dir, candidate)


def _allocate_unique_media_target(base_name: str, ext: str, target_dir: str = '.') -> str:
    if ext and not ext.startswith('.'):
        ext = f'.{ext}'
    for idx in itertools.count(0):
        target_path = _format_media_target(base_name, ext, target_dir, idx)
        if not (os.path.exists(target_path) or os.path.islink(target_path)):
            return target_path
    return _format_media_target(base_name, ext, target_dir, 0)


def _publish_mesio_file(src_path: str, base_name: str, ext: str, target_dir: str = '.') -> str:
    if ext and not ext.startswith('.'):
        ext = f'.{ext}'
    with NamedLock('mesio_publish_target'):
        for idx in itertools.count(0):
            dst = _format_media_target(base_name, ext, target_dir, idx)
            if os.name == 'nt':
                if os.path.exists(dst) or os.path.islink(dst):
                    continue
                try:
                    _rename_with_retry(src_path, dst)
                    return dst
                except FileExistsError:
                    continue
            else:
                try:
                    os.link(src_path, dst)
                except FileExistsError:
                    continue
                except OSError as e:
                    if e.errno not in _HARDLINK_UNSUPPORTED_ERRNOS:
                        raise
                    if os.path.exists(dst) or os.path.islink(dst):
                        continue
                    try:
                        _rename_with_retry(src_path, dst)
                        return dst
                    except FileExistsError:
                        continue
                try:
                    os.unlink(src_path)
                except OSError:
                    try:
                        os.unlink(dst)
                    except OSError:
                        pass
                    raise
                return dst
    return dst


def _write_mesio_meta(meta_path: str, meta: dict) -> None:
    meta_dir = os.path.dirname(meta_path) or '.'
    tmp_meta_path = os.path.join(meta_dir, f'.meta.json.tmp.{os.getpid()}.{threading.get_ident()}')
    try:
        with open(tmp_meta_path, 'w', encoding='utf-8') as f:
            json.dump(meta, f, ensure_ascii=False)
        os.replace(tmp_meta_path, meta_path)
    except Exception:
        try:
            if os.path.exists(tmp_meta_path):
                os.remove(tmp_meta_path)
        except OSError:
            pass
        raise


def _is_live_mesio_pid(pid: int) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return False
        proc_name = (proc.name() or '').lower()
        if 'mesio' in proc_name:
            return True
        cmdline = proc.cmdline() or []
        return any('mesio' in str(arg).lower() for arg in cmdline)
    except psutil.Error:
        return False


def _normalize_mesio_path(path_str: str) -> str:
    return os.path.normcase(os.path.abspath(os.path.normpath(path_str)))


def _rename_with_retry(src: str, dst: str, retries: int = 3, delay: float = 0.1) -> None:
    for attempt in range(retries + 1):
        try:
            os.rename(src, dst)
            return
        except PermissionError:
            if attempt >= retries:
                raise
            time.sleep(delay)


def _list_sorted_mesio_media_stats(session_dir: str):
    entries = []
    if not os.path.isdir(session_dir):
        return entries
    for name in os.listdir(session_dir):
        src_path = os.path.join(session_dir, name)
        if not os.path.isfile(src_path):
            continue
        _, ext = os.path.splitext(name)
        if ext.lower() not in _MESIO_MEDIA_EXTENSIONS:
            continue
        try:
            st = os.stat(src_path)
        except FileNotFoundError:
            continue
        match = _MESIO_SEG_INDEX_RE.search(name)
        seg_index = int(match.group(1)) if match else float('inf')
        entries.append(((seg_index, st.st_mtime, name), src_path, name, ext, st.st_size, st.st_mtime_ns))
    entries.sort(key=lambda item: item[0])
    return [(src_path, name, ext, size, mtime_ns) for _, src_path, name, ext, size, mtime_ns in entries]


def _list_sorted_mesio_media(session_dir: str):
    return [
        (src_path, name, ext, size)
        for src_path, name, ext, size, _ in _list_sorted_mesio_media_stats(session_dir)
    ]


def _try_register_mesio_file(database_row_id: Optional[int], file_basename: str, log_target: str) -> bool:
    if database_row_id is None:
        return True
    try:
        from biliup.database.models import StreamerInfo
        with SessionLocal() as db:
            if db.get(StreamerInfo, database_row_id) is not None:
                update_file_list(db, database_row_id, file_basename)
        return True
    except Exception as e:
        logger.warning(f"登记恢复的 mesio 录像到数据库失败 ({log_target}): {e}")
        return False


def recover_stale_mesio_tmp(tmp_root: str = '.mesio_tmp', target_dir: str = '.') -> List[str]:
    recovered: List[str] = []
    if not os.path.isdir(tmp_root):
        return recovered
    if target_dir and target_dir != '.':
        os.makedirs(target_dir, exist_ok=True)
    use_cwd = not target_dir or target_dir == '.'

    for entry in sorted(os.listdir(tmp_root)):
        session_dir = os.path.join(tmp_root, entry)
        if not os.path.isdir(session_dir):
            continue
        meta_path = os.path.join(session_dir, '.meta.json')
        base_name = entry
        database_row_id = None
        meta: Optional[dict] = None
        live_pid = None
        orig_pending_db_files: List[str] = []
        if os.path.isfile(meta_path):
            try:
                with open(meta_path, 'r', encoding='utf-8') as f:
                    loaded_meta = json.load(f)
                if isinstance(loaded_meta, dict):
                    meta = loaded_meta
                    meta_base = meta.get('base_name')
                    if isinstance(meta_base, str) and meta_base.strip():
                        base_name = os.path.basename(meta_base.strip()) or entry
                    raw_row_id = meta.get('database_row_id')
                    if not isinstance(raw_row_id, bool):
                        try:
                            parsed_row_id = int(raw_row_id)
                            if parsed_row_id > 0:
                                database_row_id = parsed_row_id
                        except (TypeError, ValueError):
                            pass
                    raw_pid = meta.get('pid')
                    if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0:
                        live_pid = raw_pid
                    raw_pending = meta.get('pending_db_files')
                    if isinstance(raw_pending, list):
                        for item in raw_pending:
                            if isinstance(item, str) and item.strip():
                                fname = os.path.basename(item.strip())
                                if fname and fname not in orig_pending_db_files:
                                    orig_pending_db_files.append(fname)
            except Exception as e:
                logger.warning(f"读取残留 mesio 会话元数据失败 ({meta_path}): {e}")

        if live_pid is not None and _is_live_mesio_pid(live_pid):
            logger.warning(f"检测到活动 mesio 进程 (pid={live_pid}) 仍在写入，跳过恢复会话目录: {session_dir}")
            continue

        reg_failed = False
        pending_db_files: List[str] = []
        for fname in orig_pending_db_files:
            pending_target = fname if use_cwd else os.path.join(target_dir, fname)
            if not os.path.isfile(pending_target):
                continue
            if not _try_register_mesio_file(database_row_id, fname, pending_target):
                reg_failed = True
                if fname not in pending_db_files:
                    pending_db_files.append(fname)

        move_failed = False
        for src_path, _name, ext, size in _list_sorted_mesio_media(session_dir):
            if size == 0:
                try:
                    os.remove(src_path)
                except OSError as e:
                    logger.warning(f"删除残留空媒体文件失败 ({src_path}): {e}")
                continue
            try:
                dst = _publish_mesio_file(src_path, base_name, ext, target_dir)
                recovered.append(dst)
                logger.info(f"恢复残留 mesio 录像: {src_path} -> {dst}")
            except OSError as e:
                move_failed = True
                logger.error(f"恢复残留 mesio 录像失败 ({src_path}): {e}")
                continue
            dst_name = os.path.basename(dst)
            if not _try_register_mesio_file(database_row_id, dst_name, dst):
                reg_failed = True
                if dst_name not in pending_db_files:
                    pending_db_files.append(dst_name)

        for name in os.listdir(session_dir):
            if name == '.meta.json':
                continue
            other_path = os.path.join(session_dir, name)
            if os.path.isfile(other_path):
                try:
                    if os.path.getsize(other_path) == 0:
                        os.remove(other_path)
                except OSError:
                    pass

        if reg_failed or pending_db_files:
            updated_meta = dict(meta) if isinstance(meta, dict) else {'base_name': base_name}
            if database_row_id is not None and 'database_row_id' not in updated_meta:
                updated_meta['database_row_id'] = database_row_id
            updated_meta['pending_db_files'] = pending_db_files
            try:
                _write_mesio_meta(meta_path, updated_meta)
            except OSError as e:
                logger.warning(f"更新残留 mesio 元数据失败 ({meta_path}): {e}")
        elif move_failed and orig_pending_db_files and isinstance(meta, dict) and os.path.isfile(meta_path):
            updated_meta = dict(meta)
            updated_meta.pop('pending_db_files', None)
            try:
                _write_mesio_meta(meta_path, updated_meta)
            except OSError as e:
                logger.warning(f"更新残留 mesio 元数据失败 ({meta_path}): {e}")
        elif not move_failed and not reg_failed and not pending_db_files and os.path.isfile(meta_path):
            try:
                os.remove(meta_path)
            except OSError as e:
                logger.warning(f"删除残留 mesio 元数据失败 ({meta_path}): {e}")

        try:
            os.rmdir(session_dir)
        except OSError:
            pass

    try:
        os.rmdir(tmp_root)
    except OSError:
        pass

    return recovered


def _get_low_disk_soft_info(plugin_msg: str) -> Optional[tuple]:
    try:
        threshold_gb = float(config.get('disk_upload_threshold_gb', 0) or 0)
    except (ValueError, TypeError):
        threshold_gb = 0.0
    if threshold_gb <= 0:
        return None
    try:
        free_bytes = shutil.disk_usage('.').free
    except OSError as e:
        logger.warning(f"{plugin_msg}: 检测磁盘剩余空间失败，跳过本次软水位检查: {e}")
        return None
    threshold_bytes = threshold_gb * 1024 * 1024 * 1024
    if free_bytes < threshold_bytes:
        return free_bytes / (1024 ** 3), threshold_gb
    return None


class DownloadBase(ABC):
    _lifecycle_init_lock = threading.Lock()

    def _ensure_lifecycle_state(self) -> None:
        d = self.__dict__
        if '_stop_event' in d and '_proc_lock' in d and '_active_procs' in d and '_disk_full_triggered' in d:
            return
        with DownloadBase._lifecycle_init_lock:
            d.setdefault('_stop_event', threading.Event())
            d.setdefault('_proc_lock', threading.Lock())
            d.setdefault('_active_procs', {})
            d.setdefault('_disk_full_triggered', False)

    @property
    def _stop_event(self) -> threading.Event:
        ev = self.__dict__.get('_stop_event')
        if ev is not None:
            return ev
        self._ensure_lifecycle_state()
        return self.__dict__['_stop_event']

    @_stop_event.setter
    def _stop_event(self, value: threading.Event) -> None:
        self.__dict__['_stop_event'] = value

    def __init__(self, fname, url, suffix=None, opt_args=None):
        self.room_title = None
        if opt_args is None:
            opt_args = []
        self.fname = fname
        self.url = url
        # 录制后保存文件格式而非源流格式 对应原配置文件format 仅ffmpeg及streamlink生效
        if not suffix:
            logger.error(f'检测到suffix不存在，请补充后缀')
        else:
            self.suffix = suffix.lower()
        self.live_cover_path = None
        self.database_row_id = 0
        self.downloader = config.get('downloader', 'stream-gears')
        self.mesio_path = config.get('mesio_path')
        self._mesio_soft_triggered = False
        self._prefer_ffmpeg_for_segment_recheck = False
        self._last_effective_segment_sec = None
        self._retryable_failure = False
        self._did_download_in_run = False
        self._skip_penalty_update = False
        # ffmpeg.exe -i  http://vfile1.grtn.cn/2018/1542/0254/3368/154202543368.ssm/154202543368.m3u8
        # -c copy -bsf:a aac_adtstoasc -movflags +faststart output.mp4
        self.raw_stream_url = None

        # 主播单独传参会覆盖全局设置。例如新增了一个全局的filename_prefix参数，在下面添加self.filename_prefix = config.get('filename_prefix'),
        # 即可通过self.filename_prefix在下载或者上传时候传递主播单独的设置参数用于调用（如果该主播有设置单独参数，将会优先使用单独参数；如无，则会优先你用全局参数。）
        self.filename_prefix = config.get('filename_prefix')
        self.use_live_cover = config.get('use_live_cover', False)
        self.opt_args = opt_args
        self.live_cover_url = None
        self.fake_headers = {
            'accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'accept-encoding': DEFAULT_ACCEPT_ENCODING,
            'accept-language': 'zh-CN,zh;q=0.8,en-US;q=0.5,en;q=0.3',
            'user-agent': random_user_agent(),
        }
        self.stream_headers = copy.deepcopy(self.fake_headers)
        self.segment_time = config.get('segment_time', '01:00:00')
        self.time_range = config.get('time_range')
        self.excluded_keywords = config.get('excluded_keywords')
        self.file_size = config.get('file_size')
        self._init_stream_read_timeout = config.get('stream_read_timeout')
        self.stream_read_timeout = self._init_stream_read_timeout
        self._init_stream_stall_timeout = config.get('stream_stall_timeout', 60)
        self.stream_stall_timeout = self._init_stream_stall_timeout
        self._disk_full_triggered = False

        # 是否是下载模式 跳过下播检测
        self.is_download = False

        # 分段后处理
        self.segment_processor = config.get('segment_processor')
        self.segment_processor_thread = []
        # 分段后处理并行
        self.segment_processor_parallel = config.get('segment_processor_parallel', False)

        # 弹幕客户端
        self.danmaku: Optional[IDanmakuClient] = None

        self._stop_event = threading.Event()
        self._proc_lock = threading.Lock()
        self._active_procs: Dict[int, tuple] = {}
        self._explicit_overrides: set = set()

        self.platform = self.__class__.__name__
        self.plugin_msg = f"[{self.platform}]{self.fname} - {self.url}"

    def _register_proc(
        self,
        proc,
        graceful_stop: Optional[Callable[[], None]] = None,
        wake_event: Optional[threading.Event] = None,
    ) -> None:
        if proc is None:
            return
        self._ensure_lifecycle_state()
        with self._proc_lock:
            self._active_procs[id(proc)] = (proc, graceful_stop, wake_event)
            stop_now = self._stop_event.is_set()
        if stop_now:
            if wake_event is not None:
                try:
                    wake_event.set()
                except Exception:
                    pass
            self._send_proc_graceful_stop(proc, graceful_stop)
            exited = False
            try:
                if hasattr(proc, 'poll') and proc.poll() is not None:
                    exited = True
                elif hasattr(proc, 'wait'):
                    proc.wait(timeout=2.0)
                    exited = not (hasattr(proc, 'poll') and proc.poll() is None)
            except subprocess.TimeoutExpired:
                exited = False
            except Exception:
                exited = not (hasattr(proc, 'poll') and proc.poll() is None)
            if not exited:
                try:
                    if hasattr(proc, 'kill'):
                        proc.kill()
                    if hasattr(proc, 'wait'):
                        proc.wait(timeout=1.0)
                except Exception:
                    logger.debug(f"{self.plugin_msg}: 强制结束晚注册子进程失败", exc_info=True)

    def _unregister_proc(self, proc) -> None:
        if proc is None:
            return
        self._ensure_lifecycle_state()
        with self._proc_lock:
            self._active_procs.pop(id(proc), None)

    def _send_proc_graceful_stop(self, proc, graceful_stop: Optional[Callable[[], None]] = None) -> None:
        if proc is None:
            return
        try:
            if hasattr(proc, 'poll') and proc.poll() is not None:
                return
        except Exception:
            pass
        if graceful_stop is not None:
            try:
                graceful_stop()
                return
            except Exception:
                logger.debug(f"{self.plugin_msg}: 执行自定义优雅停止失败，尝试 terminate 兜底", exc_info=True)
        try:
            if hasattr(proc, 'terminate'):
                proc.terminate()
            elif hasattr(proc, 'send_signal') and os.name != 'nt':
                proc.send_signal(signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError:
            pass
        except Exception:
            logger.debug(f"{self.plugin_msg}: 发送子进程停止信号失败", exc_info=True)

    def _begin_stop(self) -> List:
        self._ensure_lifecycle_state()
        self._stop_event.set()
        # 不在此处提前调用 danmaku.stop()，避免删除临时 XML 导致子进程退出收尾保存末段弹幕丢失；
        # 弹幕客户端由 run() 的 finally 块在分段保存完成后统一关闭。
        with self._proc_lock:
            entries = list(self._active_procs.values())
        for proc, graceful_stop, wake_event in entries:
            if wake_event is not None:
                try:
                    wake_event.set()
                except Exception:
                    pass
            self._send_proc_graceful_stop(proc, graceful_stop)
        return [proc for proc, _, _ in entries]

    def _finish_stop(self, procs: List, deadline: float) -> None:
        _finish_stop_procs(procs, deadline, log_prefix=f"{self.plugin_msg}: ")

    def request_stop(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + max(0.0, float(timeout))
        procs = self._begin_stop()
        self._finish_stop(procs, deadline)

    def on_non_upstream_abort(self) -> None:
        """本地磁盘写满或外部主动停录退出时的可覆写钩子（默认 no-op）。"""
        pass

    def _get_stream_read_timeout(self, default_sec: int) -> int:
        d = self.__dict__
        explicit = d.get('_explicit_overrides')
        inst_val = d.get('stream_read_timeout', _MISSING)
        init_val = d.get('_init_stream_read_timeout', _MISSING)
        is_explicit = (
            isinstance(explicit, set)
            and 'stream_read_timeout' in explicit
            and inst_val not in (_MISSING, None, '')
        ) or (inst_val is not _MISSING and inst_val != init_val)
        if is_explicit:
            raw = inst_val
        else:
            live_val = config.get('stream_read_timeout')
            raw = live_val if live_val not in (None, '') else default_sec
        if raw in (None, '') or isinstance(raw, bool):
            return default_sec
        try:
            fval = float(raw)
            if not math.isfinite(fval):
                return default_sec
            sec = int(fval)
            return sec if sec > 0 else default_sec
        except (ValueError, TypeError, OverflowError):
            return default_sec

    def _get_stream_stall_timeout(self) -> float:
        d = self.__dict__
        explicit = d.get('_explicit_overrides')
        inst_val = d.get('stream_stall_timeout', _MISSING)
        init_val = d.get('_init_stream_stall_timeout', _MISSING)
        is_explicit = (
            isinstance(explicit, set)
            and 'stream_stall_timeout' in explicit
            and inst_val not in (_MISSING, None, '')
        ) or (inst_val is not _MISSING and inst_val != init_val)
        if is_explicit:
            raw = inst_val
        else:
            live_val = config.get('stream_stall_timeout')
            raw = live_val if live_val not in (None, '') else 60
        if raw in (None, ''):
            return 60.0
        if isinstance(raw, bool):
            return 60.0 if raw else 0.0
        try:
            fval = float(raw)
            if not math.isfinite(fval):
                return 60.0
            return fval
        except (ValueError, TypeError, OverflowError):
            return 60.0

    def _remove_invalid_media_file(self, file_path: str, size: int, reason: str) -> None:
        try:
            if os.path.exists(file_path):
                os.remove(file_path)
            logger.warning(f"{self.plugin_msg}: 清理无效残片 ({file_path}, {size} bytes, 原因: {reason})")
        except OSError as e:
            logger.warning(f"{self.plugin_msg}: 清理无效残片失败 ({file_path}): {e}")

    @abstractmethod
    async def acheck_stream(self, is_check=False):
        # is_check 是否是检测模式 检测模式可以忽略只有下载时需要的耗时操作
        raise NotImplementedError()

    def should_record(self):
        cooldown_remaining = _get_disk_full_cooldown_remaining()
        if cooldown_remaining > 0:
            global _disk_full_last_log_ts
            now_mono = time.monotonic()
            should_log = False
            with _disk_full_lock:
                if now_mono - _disk_full_last_log_ts >= 30.0:
                    _disk_full_last_log_ts = now_mono
                    should_log = True
            if should_log:
                logger.warning(
                    f"{self.plugin_msg}: 此前录制因磁盘写满触发保护冷却（剩余 {int(cooldown_remaining) + 1}s），暂停新开录制"
                )
            return False

        # 检查磁盘硬水位
        try:
            disk_stop_threshold_gb = float(config.get('disk_stop_threshold_gb', 0) or 0)
        except (ValueError, TypeError):
            disk_stop_threshold_gb = 0.0

        if disk_stop_threshold_gb > 0:
            try:
                free_bytes = shutil.disk_usage('.').free
            except OSError as e:
                logger.warning(f"{self.plugin_msg}: 检测磁盘剩余空间失败，跳过本次硬水位检查: {e}")
            else:
                threshold_bytes = disk_stop_threshold_gb * 1024 * 1024 * 1024
                if free_bytes < threshold_bytes:
                    free_gb = free_bytes / (1024 ** 3)
                    logger.error(
                        f"{self.plugin_msg}: 磁盘剩余空间 ({free_gb:.2f} GB) 低于硬水位阈值 ({disk_stop_threshold_gb} GB)，"
                        f"暂停新开录制以保护系统文件"
                    )
                    from biliup.common.notify import send_notification
                    send_notification(
                        title=f"biliup 磁盘硬水位告警: {self.fname}",
                        content=f"主播: {self.fname}\nURL: {self.url}\n磁盘剩余空间 ({free_gb:.2f} GB) 低于硬水位阈值 ({disk_stop_threshold_gb} GB)，已暂停新开录制。",
                        streamer_name=self.fname,
                        error_type="disk_stop_threshold_reached"
                    )
                    return False

        # 检查房间名
        keywords = config.get('streamers', {}).get(self.fname, {}).get('excluded_keywords')
        if keywords is None:
            keywords = getattr(self, 'excluded_keywords', None)
        if self.room_title and keywords:
            if any(kw in self.room_title for k in keywords if (kw := str(k).strip())):
                return False

        # 检查时间范围
        if not check_timerange(self.fname, url=self.url, fallback_time_range=getattr(self, 'time_range', None)):
            return False

        return True

    def download(self):
        self._last_effective_segment_sec = None
        self.update_headers(self.stream_headers)
        # print(f"{self.plugin_msg}: Plugin settings - {self.__dict__}")
        logger.debug(f"{self.plugin_msg}: Plugin settings - {self.__dict__}")
        # logger.info(f"{self.plugin_msg}: Request headers - {self.fake_headers}")
        logger.info(f"{self.plugin_msg}: Request url - {self.raw_stream_url}")
        # 调试使用边录边上传功能
        # self.downloader = 'sync-downloader'
        if self.is_download:
            if not shutil.which("ffmpeg"):
                logger.error("未安装 FFMpeg 或不存在于 PATH 内")
                logger.info("Current user's PATH is:" + (os.getenv("PATH") or ""))
                return False
            else:
                return self.ffmpeg_segment_download()

        parsed_url_path = urlparse(self.raw_stream_url).path
        if getattr(self, '_prefer_ffmpeg_for_segment_recheck', False) and self.downloader in ('mesio', 'stream-gears'):
            if shutil.which("ffmpeg"):
                logger.info(
                    f"{self.plugin_msg}: 当前分段因目标画质未就绪临时使用 ffmpeg 录制"
                    f"（分段完成后自动重新检测画质并切回 {self.downloader}）"
                )
                return self.ffmpeg_download()
            logger.warning(
                f"{self.plugin_msg}: 目标画质未就绪希望临时回退 ffmpeg，但未安装 FFmpeg 或不存在于 PATH 内，继续使用 {self.downloader}"
            )

        if self.downloader == 'mesio':
            mesio_bin = _resolve_mesio_binary(getattr(self, 'mesio_path', None))
            if mesio_bin:
                return self.mesio_download(mesio_bin)
            logger.error("未安装 mesio 或不存在于 PATH / mesio_path 内，本次下载尝试回退到 ffmpeg")

        if self.downloader != 'stream-gears':
            if not shutil.which("ffmpeg"):
                logger.error("未安装 FFMpeg 或不存在于 PATH 内，本次下载使用 stream-gears")
                logger.info("Current user's PATH is:" + (os.getenv("PATH") or ""))
            else:
                # 同步下载上传器
                if self.downloader == 'sync-downloader':
                    logger.info(f"{self.plugin_msg}: 使用同步下载器")
                    stream_info = config.get('streamers', {}).get(self.fname, {})
                    stream_info.update({'name': self.fname})
                    min_size = 10 * 1024 * 1024
                    if not self.file_size:
                        self.file_size = 2 * 1024 * 1024 * 1024
                    self.file_size = ((self.file_size + min_size - 1) // min_size) * min_size  # 向上取整
                    sync_ok = sync_download(
                        self.raw_stream_url,
                        self.stream_headers,
                        max_file_size=int(self.file_size / 1024 / 1024),
                        output_prefix=self.gen_download_filename(True),
                        stream_info=stream_info,
                        file_name_callback=lambda file_name: self.__download_segment_callback(file_name),
                        database_row_id=self.database_row_id,
                        abort_event=self._stop_event,
                        register_proc=self._register_proc,
                        unregister_proc=self._unregister_proc,
                    )
                    return bool(sync_ok) and (not self._stop_event.is_set())
                # streamlink无法处理flv,所以回退到ffmpeg
                if self.downloader == 'streamlink' and '.flv' not in parsed_url_path:
                    return self.ffmpeg_download(use_streamlink=True)
                return self.ffmpeg_download()

        if '.flv' in parsed_url_path:
            # 假定flv流
            self.suffix = 'flv'
        else:
            # 其他流stream_gears会按hls保存为ts
            self.suffix = 'ts'
        stream_gears_download(self.raw_stream_url, self.stream_headers, self.gen_download_filename(),
                              self.segment_time,
                              self.file_size,
                              lambda file_name: self.__download_segment_callback(file_name))
        return True

    def ffmpeg_segment_download(self):
        self._disk_full_triggered = False
        # ffmpeg 输入参数
        input_args = [
            '-loglevel', 'error', '-y'
        ]
        # ffmpeg 输出参数
        output_args = [
            '-bsf:a', 'aac_adtstoasc'
        ]
        read_timeout_sec = self._get_stream_read_timeout(20)
        input_args += ['-headers', ''.join('%s: %s\r\n' % x for x in self.stream_headers.items()),
                       '-rw_timeout', str(read_timeout_sec * 1_000_000)]
        if '.m3u8' in urlparse(self.raw_stream_url).path:
            input_args += ['-max_reload', '1000']

        input_args += ['-i', self.raw_stream_url]

        output_args += ['-f', 'segment']
        # output_args += ['-segment_format', self.suffix]
        output_args += ['-segment_list', 'pipe:1']
        output_args += ['-segment_list_type', 'flat']
        output_args += ['-reset_timestamps', '1']
        # output_args += ['-strftime', '1']
        if self.segment_time:
            output_args += ['-segment_time', self.segment_time]
        else:
            # 避免适配两套
            output_args += ['-segment_time', '9999:00:00']

        output_args += ['-c', 'copy']
        output_args += self.opt_args
        file_name = self.gen_download_filename(is_fmt=True)
        args = ['ffmpeg', *input_args, *output_args, f'{file_name}_%d.{self.suffix}']
        if self._stop_event.is_set():
            return False
        popen_kwargs = {
            'stdin': subprocess.DEVNULL,
            'stdout': subprocess.PIPE,
            'stderr': subprocess.PIPE,
        }
        preexec_fn = _build_pdeathsig_preexec_fn()
        if preexec_fn is not None:
            popen_kwargs['preexec_fn'] = preexec_fn
        with subprocess.Popen(args, **popen_kwargs) as proc:
            self._register_proc(proc)
            stderr_thread = None
            if proc.stderr is not None:
                def _drain_stderr():
                    try:
                        for raw_err in iter(proc.stderr.readline, b''):
                            if not isinstance(raw_err, (bytes, bytearray)):
                                break
                            err_line = raw_err.rstrip().decode(errors='ignore')
                            if err_line:
                                logger.debug(err_line)
                            if _is_disk_full_error(err_line):
                                self._disk_full_triggered = True
                                logger.error(
                                    f"{self.plugin_msg}: ffmpeg_segment 检测到磁盘写满错误 ({err_line})，立即停止以止损"
                                )
                                self._send_proc_graceful_stop(proc)
                                break
                    except Exception:
                        pass

                stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
                stderr_thread.start()
            try:
                for line in iter(proc.stdout.readline, b''):  # b'\n'-separated lines
                    try:
                        ffmpeg_file_name = line.rstrip().decode(errors='ignore').strip()
                        if not ffmpeg_file_name:
                            if self._stop_event.is_set() or self._disk_full_triggered:
                                break
                            continue
                        if not self._disk_full_triggered:
                            self._stop_event.wait(1)
                        if self._disk_full_triggered and os.path.exists(ffmpeg_file_name):
                            min_valid = max(0, int(MIN_VALID_MEDIA_BYTES))
                            seg_size = os.path.getsize(ffmpeg_file_name)
                            if seg_size == 0 or seg_size < min_valid:
                                logger.warning(
                                    f"{self.plugin_msg}: 磁盘写满期间丢弃无效分段残片 {ffmpeg_file_name} ({seg_size} bytes)"
                                )
                                try:
                                    os.remove(ffmpeg_file_name)
                                except OSError:
                                    pass
                                break
                        # 文件重命名
                        final_seg_path = f'{file_name}.{self.suffix}'
                        try:
                            _rename_with_retry(ffmpeg_file_name, final_seg_path)
                            logger.info(f'更名 {ffmpeg_file_name} 为 {final_seg_path}')
                        except OSError as rename_err:
                            if _is_disk_full_error(rename_err):
                                raise
                            logger.error(f'更名 {ffmpeg_file_name} 为 {final_seg_path} 失败', exc_info=True)
                        else:
                            self.__download_segment_callback(final_seg_path)
                            file_name = self.gen_download_filename(is_fmt=True)
                    except Exception as e:
                        if _is_disk_full_error(e):
                            self._disk_full_triggered = True
                            logger.error(f"{self.plugin_msg}: 分段处理遇到磁盘写满错误 ({e})，立即停止以止损")
                            self._send_proc_graceful_stop(proc)
                            break
                        logger.error(f'分段事件失败：{self.__class__.__name__} - {self.fname}', exc_info=True)
                    if self._stop_event.is_set() or self._disk_full_triggered:
                        break
            finally:
                if (self._disk_full_triggered or self._stop_event.is_set()) and proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        try:
                            proc.kill()
                            proc.wait(timeout=2)
                        except Exception:
                            pass
                    except Exception:
                        pass
                if stderr_thread is not None and stderr_thread.is_alive() and threading.current_thread() is not stderr_thread:
                    stderr_thread.join(timeout=2.0)
                if proc.stderr is not None:
                    try:
                        proc.stderr.close()
                    except Exception:
                        pass
                self._unregister_proc(proc)

        return (not self._stop_event.is_set()) and (not self._disk_full_triggered) and proc.returncode == 0

    def ffmpeg_download(self, use_streamlink=False):
        self._disk_full_triggered = False
        if self._stop_event.is_set():
            return False
        # streamlink进程
        streamlink_proc = None
        read_timeout_sec = self._get_stream_read_timeout(20)
        stall_timeout_sec = self._get_stream_stall_timeout()
        stall_state = {'triggered': False}
        # updatedFileList = False
        try:
            # 文件名不含后戳
            fmt_file_name = self.gen_download_filename(is_fmt=True)
            part_path = f'{fmt_file_name}.{self.suffix}.part'
            final_path = f'{fmt_file_name}.{self.suffix}'
            # ffmpeg 输入参数
            input_args = [
                # '-http_proxy', 'http://127.0.0.1:10808',
                # "-fflags", "+genpts",
            ]
            # ffmpeg 输出参数
            output_args = [
                '-c',
                'copy',
            ]
            # https://github.com/biliup/biliup/issues/991
            if use_streamlink and not self.raw_stream_url.startswith('http://localhost:'):
                streamlink_cmd = [
                    'streamlink',
                    '--stream-segment-threads', '3',
                    '--hls-playlist-reload-attempts', '1',
                    '--http-timeout', str(read_timeout_sec),
                    '--stream-timeout', str(read_timeout_sec),
                    # '--http-proxy', 'http://127.0.0.1:7890',
                    # '--hls-live-restart',
                ]
                for key, value in self.stream_headers.items():
                    streamlink_cmd.extend(['--http-header', f'{key}={value}'])
                if self.__class__.__name__ == 'Bililive':
                    # Fix: segment 不携带参数时 404
                    from urllib.parse import parse_qs
                    def parse_query_params(url: str) -> List[str]:
                        query_params = []
                        params = url.split('?')[-1]
                        whitelist = ['uparams', 'upsig', 'sigparams', 'sign', 'flvsk', 'sk', 'mid', 'site']
                        data = parse_qs(params)
                        whitelist.extend(data.get('sigparams', [''])[0].split(','))
                        whitelist.extend(data.get('uparams', [''])[0].split(','))
                        if not params or params.startswith('http'):
                            return query_params
                        for param in params.split('&'):
                            if param.split('=')[0] not in whitelist:
                                continue
                            query_params.extend(["--http-query-param", param])
                        return query_params
                    streamlink_cmd.extend(parse_query_params(self.raw_stream_url))
                streamlink_cmd.extend([
                    self.raw_stream_url,
                    'best',
                    '-O'
                ])
                sl_kwargs = {'stdout': subprocess.PIPE}
                sl_preexec = _build_pdeathsig_preexec_fn()
                if sl_preexec is not None:
                    sl_kwargs['preexec_fn'] = sl_preexec
                streamlink_proc = subprocess.Popen(streamlink_cmd, **sl_kwargs)
                self._register_proc(streamlink_proc)
                if self._stop_event.is_set():
                    return False
                input_uri = 'pipe:0'
            else:
                input_args += ['-headers', ''.join('%s: %s\r\n' % x for x in self.stream_headers.items()),
                               '-rw_timeout', str(read_timeout_sec * 1_000_000)]
                if '.m3u8' in urlparse(self.raw_stream_url).path:
                    input_args += ['-max_reload', '1000']
                input_uri = self.raw_stream_url

            input_args += ['-i', input_uri]

            effective_segment_time = self.segment_time
            if getattr(self, '_prefer_ffmpeg_for_segment_recheck', False):
                raw_recheck_max = config.get('bili_transcode_recheck_max_segments')
                if raw_recheck_max in (None, ''):
                    recheck_max = 3
                elif isinstance(raw_recheck_max, bool):
                    recheck_max = 0 if not raw_recheck_max else 3
                else:
                    try:
                        recheck_max = max(0, int(raw_recheck_max))
                    except (ValueError, TypeError):
                        recheck_max = 3
                if getattr(self, '_transcode_recheck_count', 1) <= recheck_max:
                    raw_recheck_seg = config.get('bili_transcode_recheck_segment_time')
                    recheck_seg = raw_recheck_seg.strip() if isinstance(raw_recheck_seg, str) else raw_recheck_seg
                    recheck_seg = recheck_seg or '00:10:00'
                    recheck_sec = _parse_recheck_duration_seconds(recheck_seg)
                    seg_sec = _parse_recheck_duration_seconds(self.segment_time)
                    if recheck_sec is not None and (seg_sec is None or recheck_sec < seg_sec):
                        effective_segment_time = (
                            recheck_seg
                            if isinstance(recheck_seg, str)
                            else f"{recheck_sec // 3600:02}:{(recheck_sec % 3600) // 60:02}:{recheck_sec % 60:02}"
                        )
            if isinstance(effective_segment_time, (int, float)) and not isinstance(effective_segment_time, bool):
                eff_sec = int(effective_segment_time)
                effective_segment_time = str(eff_sec) if eff_sec > 0 else None
            duration = get_duration(effective_segment_time, self.time_range)
            self._last_effective_segment_sec = _parse_recheck_duration_seconds(duration)
            if duration:
                output_args += ['-to', str(duration)]
            if self.file_size:
                output_args += ['-fs', str(self.file_size)]

            output_args += self.opt_args

            if self.suffix == 'mp4':
                output_args += ['-bsf:a', 'aac_adtstoasc', '-f', 'mp4']
            elif self.suffix == 'ts':
                output_args += ['-f', 'mpegts']
            elif self.suffix == 'mkv':
                output_args += ['-f', 'matroska']
            else:
                output_args += ['-f', self.suffix]

            if self._stop_event.is_set():
                return False
            args = ['ffmpeg', '-y', *input_args, *output_args, part_path]
            ff_kwargs = {
                'stdin': subprocess.DEVNULL if not streamlink_proc else streamlink_proc.stdout,
                'stdout': subprocess.PIPE,
                'stderr': subprocess.STDOUT,
            }
            ff_preexec = _build_pdeathsig_preexec_fn()
            if ff_preexec is not None:
                ff_kwargs['preexec_fn'] = ff_preexec
            with subprocess.Popen(args, **ff_kwargs) as proc:
                self._register_proc(proc)
                watchdog_stop = threading.Event()
                watchdog_thread = None
                if stall_timeout_sec > 0:
                    def _ffmpeg_stall_watchdog():
                        last_size = 0
                        last_growth_ts = time.monotonic()
                        poll_interval = min(2.0, max(0.02, stall_timeout_sec / 4.0))
                        while not watchdog_stop.wait(poll_interval):
                            if self._stop_event.is_set() or self._disk_full_triggered:
                                break
                            try:
                                if proc.poll() is not None:
                                    break
                            except Exception:
                                break
                            try:
                                cur_size = os.path.getsize(part_path)
                            except OSError:
                                cur_size = 0
                            now = time.monotonic()
                            if cur_size > last_size:
                                last_size = cur_size
                                last_growth_ts = now
                            elif now - last_growth_ts >= stall_timeout_sec:
                                logger.warning(
                                    f"{self.plugin_msg}: 检测到假死流/黑洞流（{part_path} 连续 {stall_timeout_sec:g}s 无字节增长），主动终止拉流并触发重连"
                                )
                                stall_state['triggered'] = True
                                for target_proc in (proc, streamlink_proc):
                                    if target_proc is None:
                                        continue
                                    try:
                                        if target_proc.poll() is None:
                                            target_proc.terminate()
                                    except OSError:
                                        pass
                                for target_proc in (proc, streamlink_proc):
                                    if target_proc is None:
                                        continue
                                    try:
                                        if target_proc.poll() is None:
                                            try:
                                                target_proc.wait(timeout=5)
                                            except subprocess.TimeoutExpired:
                                                target_proc.kill()
                                                target_proc.wait(timeout=2)
                                    except Exception:
                                        pass
                                break

                    watchdog_thread = threading.Thread(
                        target=_ffmpeg_stall_watchdog,
                        daemon=True,
                        name=f"ffmpeg_watchdog_{self.database_row_id}_{os.getpid()}",
                    )
                    watchdog_thread.start()

                try:
                    if streamlink_proc and streamlink_proc.stdout:
                        try:
                            streamlink_proc.stdout.close()
                        except Exception:
                            pass
                    for line in iter(proc.stdout.readline, b''):  # b'\n'-separated lines
                        decode_line = line.rstrip().decode(errors='ignore')
                        print(decode_line)
                        logger.debug(decode_line)
                        if _is_disk_full_error(decode_line):
                            self._disk_full_triggered = True
                            logger.error(f"{self.plugin_msg}: ffmpeg 检测到磁盘写满/单文件大小超限错误 ({decode_line})，立即终止录制以止损")
                            self._send_proc_graceful_stop(proc)
                            if streamlink_proc is not None:
                                self._send_proc_graceful_stop(streamlink_proc)
                            break
                finally:
                    watchdog_stop.set()
                    if watchdog_thread is not None and watchdog_thread.is_alive() and threading.current_thread() is not watchdog_thread:
                        watchdog_thread.join(timeout=5)
                    if (self._disk_full_triggered or stall_state['triggered'] or self._stop_event.is_set()) and proc.poll() is None:
                        try:
                            proc.terminate()
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            try:
                                proc.kill()
                                proc.wait(timeout=2)
                            except Exception:
                                pass
                        except Exception:
                            pass
                    self._unregister_proc(proc)

            is_abnormal = bool(self._disk_full_triggered) or bool(stall_state['triggered']) or (proc.returncode != 0)
            if not is_abnormal:
                if os.path.isfile(part_path):
                    try:
                        part_size = os.path.getsize(part_path)
                    except OSError:
                        part_size = 0
                    if part_size == 0:
                        self._remove_invalid_media_file(part_path, 0, reason='0 字节空文件')
                    else:
                        self._finalize_ffmpeg_segment(part_path, final_path)
                return (not self._stop_event.is_set()) and (not self._disk_full_triggered)
            else:
                if os.path.isfile(part_path):
                    try:
                        part_size = os.path.getsize(part_path)
                    except OSError:
                        part_size = 0
                    min_valid = max(0, int(MIN_VALID_MEDIA_BYTES))
                    if part_size == 0 or (self._disk_full_triggered and part_size < min_valid):
                        reason = '0 字节空文件' if part_size == 0 else '磁盘写满极小残片'
                        self._remove_invalid_media_file(part_path, part_size, reason=reason)
                    else:
                        self._finalize_ffmpeg_segment(part_path, final_path)
                return False
        except OSError as e:
            if _is_disk_full_error(e):
                self._disk_full_triggered = True
                logger.error(f"{self.plugin_msg}: ffmpeg 下载过程中遇到磁盘写满异常 ({e})，立即止损")
                return False
            raise
        finally:
            try:
                if streamlink_proc:
                    try:
                        if streamlink_proc.stdout:
                            try:
                                streamlink_proc.stdout.close()
                            except Exception:
                                pass
                        streamlink_proc.terminate()
                        streamlink_proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        streamlink_proc.kill()
                        try:
                            streamlink_proc.wait(timeout=5)
                        except Exception:
                            pass
                    finally:
                        self._unregister_proc(streamlink_proc)
            except:
                logger.exception(f'terminate {self.fname} failed')

    def mesio_download(self, mesio_bin: str) -> bool:
        self._disk_full_triggered = False
        if self._stop_event.is_set():
            return False
        self._mesio_soft_triggered = False
        session_start_ts = time.time()
        session_tmp_dir = os.path.join(
            '.mesio_tmp',
            f'{self.database_row_id}_{int(session_start_ts * 1000)}_{os.getpid()}',
        )
        try:
            os.makedirs(session_tmp_dir, exist_ok=True)
        except OSError as e:
            if _is_disk_full_error(e):
                self._disk_full_triggered = True
                logger.error(f"{self.plugin_msg}: 创建 mesio 临时目录失败（磁盘写满）: {e}")
                return False
            raise

        def _render_base_name(fallback: str, ts: Optional[float] = None) -> str:
            try:
                tmpl = self.gen_download_filename(is_fmt=False)
                render_time = time.localtime(ts) if ts is not None else time.localtime()
                rendered = time.strftime(
                    tmpl.encode("unicode-escape").decode(),
                    render_time,
                ).encode().decode("unicode-escape")
                rendered = _sanitize_filename_chars(rendered, strip_edges=True) or rendered.strip()
                rendered = _truncate_preserving_timestamp_and_tail(
                    rendered, MAX_FILENAME_BODY_BYTES, preserve_percent_pairs=False
                ).strip().rstrip('.').strip()
                return rendered or fallback
            except Exception:
                return _truncate_preserving_timestamp_and_tail(
                    fallback, MAX_FILENAME_BODY_BYTES, preserve_percent_pairs=False
                ).strip().rstrip('.').strip() or 'mesio'

        safe_fallback = re.sub(r'[\\/:*?"<>|%\s]+', '_', str(self.fname or 'mesio')).strip('_') or 'mesio'
        safe_fallback = _truncate_utf8_bytes(safe_fallback, 160).strip('_') or 'mesio'
        session_base_name = _render_base_name(f'{safe_fallback}_{int(session_start_ts)}', ts=session_start_ts)
        meta_path = os.path.join(session_tmp_dir, '.meta.json')
        session_meta = {
            'name': self.fname,
            'base_name': session_base_name,
            'database_row_id': self.database_row_id,
        }
        try:
            _write_mesio_meta(meta_path, session_meta)
        except OSError as e:
            if _is_disk_full_error(e):
                self._disk_full_triggered = True
                logger.error(f"{self.plugin_msg}: 写入 mesio 会话元数据失败（磁盘写满）: {e}")
                return False
            logger.warning(f"{self.plugin_msg}: 写入 mesio 会话元数据失败: {e}")

        read_timeout_sec = self._get_stream_read_timeout(30)
        stall_timeout_sec = self._get_stream_stall_timeout()
        cmd = [
            mesio_bin,
            '--fix',
            '--disable-log-file',
            '-o', session_tmp_dir,
            '-n', 'seg_%i',
            '--connect-timeout', '20',
            '--read-timeout', str(read_timeout_sec),
        ]
        if isinstance(self.stream_headers, dict):
            for key, value in self.stream_headers.items():
                if key is None or value is None:
                    continue
                clean_key = str(key).replace('\r', '').replace('\n', '').strip()
                if clean_key.lower() == 'accept-encoding':
                    continue
                clean_val = str(value).replace('\r', '').replace('\n', '').strip()
                if clean_key and clean_val:
                    cmd.extend(['-H', f'{clean_key}: {clean_val}'])

        duration_str = get_duration(self.segment_time, self.time_range)
        total_sec = _parse_recheck_duration_seconds(duration_str)
        if total_sec is not None and total_sec > 0:
            cmd.extend(['-d', f'{total_sec}s'])

        if self.file_size is not None and self.file_size != '':
            try:
                file_size_int = int(self.file_size)
            except (ValueError, TypeError):
                file_size_int = 0
            if file_size_int > 0:
                cmd.extend(['-m', f'{file_size_int}B'])

        cmd.append(self.raw_stream_url)

        log_lock = threading.Lock()
        recent_lines = collections.deque(maxlen=30)
        explicitly_closed_paths = set()
        closed_event = threading.Event()
        seg_start_times: Dict[str, float] = {}
        first_segment_recorded = False
        fallback_stable_fingerprints: Dict[str, Tuple[int, int]] = {}
        proc = None
        log_thread = None
        segments_moved = 0
        stop_requested = False
        stopped_by_timerange = False
        stalled_triggered = False
        stop_deadline = 0.0
        last_progress_ts = time.monotonic()
        last_progress_state = (0, 0)

        def _record_seg_start_time(src_path: str, norm_src: str, name: str) -> float:
            nonlocal first_segment_recorded
            if norm_src in seg_start_times:
                return seg_start_times[norm_src]
            try:
                birth_ts = get_file_birth_timestamp(src_path)
            except OSError:
                birth_ts = None
            match = _MESIO_SEG_INDEX_RE.search(name)
            seg_index = int(match.group(1)) if match else None
            if not first_segment_recorded or seg_index == 0:
                start_ts = session_start_ts
                if birth_ts is not None and birth_ts < start_ts:
                    start_ts = birth_ts
                first_segment_recorded = True
            else:
                start_ts = birth_ts if birth_ts is not None else time.time()
            seg_start_times[norm_src] = start_ts
            return start_ts

        def _read_stdout():
            stdout = proc.stdout if proc is not None else None
            if stdout is None:
                closed_event.set()
                return
            try:
                while True:
                    raw_line = stdout.readline()
                    if not raw_line:
                        break
                    if isinstance(raw_line, bytes):
                        line = raw_line.decode('utf-8', errors='replace').rstrip('\r\n')
                    else:
                        line = str(raw_line).rstrip('\r\n')
                    logger.debug(f"{self.plugin_msg}[mesio]: {line}")
                    _write_mesio_log(self.plugin_msg, line)
                    with log_lock:
                        recent_lines.append(line)
                    if _is_disk_full_error(line):
                        self._disk_full_triggered = True
                        logger.error(f"{self.plugin_msg}: mesio 检测到磁盘写满/文件大小超限错误 ({line})，立即终止以止损")
                        closed_event.set()
                    match = _MESIO_CLOSED_SEGMENT_RE.search(line)
                    if match:
                        raw_path = match.group(1).strip()
                        if len(raw_path) >= 2 and raw_path[0] == raw_path[-1] and raw_path[0] in ('"', "'"):
                            raw_path = raw_path[1:-1].strip()
                        if raw_path:
                            norm_candidates = {_normalize_mesio_path(raw_path)}
                            if not os.path.isabs(raw_path) and not os.path.dirname(raw_path):
                                norm_candidates.add(_normalize_mesio_path(os.path.join(session_tmp_dir, raw_path)))
                            with log_lock:
                                explicitly_closed_paths.update(norm_candidates)
                            closed_event.set()
            except (ValueError, OSError):
                pass
            finally:
                closed_event.set()

        def _flush_closed_segments(final: bool) -> int:
            with log_lock:
                closed_snapshot = set(explicitly_closed_paths)
            media_files = _list_sorted_mesio_media_stats(session_tmp_dir)
            if not media_files:
                fallback_stable_fingerprints.clear()
                return 0
            disk_full = bool(getattr(self, '_disk_full_triggered', False))
            proc_returncode = proc.returncode if proc is not None else None
            is_abnormal = disk_full or (proc is None) or (proc_returncode is not None and proc_returncode != 0)
            min_valid = max(0, int(MIN_VALID_MEDIA_BYTES))
            moved_count = 0
            last_idx = len(media_files) - 1
            active_norm_paths = set()
            for idx, (src_path, name, ext, size, mtime_ns) in enumerate(media_files):
                norm_src = _normalize_mesio_path(src_path)
                active_norm_paths.add(norm_src)
                seg_ts = _record_seg_start_time(src_path, norm_src, name)

                if final:
                    if size == 0 or (disk_full and size < min_valid):
                        reason = '0 字节空文件' if size == 0 else '磁盘写满极小残片'
                        try:
                            os.remove(src_path)
                            if size > 0:
                                logger.warning(f"{self.plugin_msg}: 清理 mesio {reason} ({src_path}, {size} bytes)")
                        except OSError as e:
                            logger.warning(f"{self.plugin_msg}: 删除 mesio 无效残片失败 ({src_path}): {e}")
                        else:
                            seg_start_times.pop(norm_src, None)
                            fallback_stable_fingerprints.pop(norm_src, None)
                        continue
                else:
                    if size <= 0:
                        fallback_stable_fingerprints.pop(norm_src, None)
                        continue
                    if disk_full and size < min_valid:
                        try:
                            os.remove(src_path)
                            logger.warning(f"{self.plugin_msg}: 清理 mesio 磁盘写满极小残片 ({src_path}, {size} bytes)")
                        except OSError as e:
                            logger.warning(f"{self.plugin_msg}: 删除 mesio 无效残片失败 ({src_path}): {e}")
                        else:
                            seg_start_times.pop(norm_src, None)
                            fallback_stable_fingerprints.pop(norm_src, None)
                        continue
                    if norm_src not in closed_snapshot:
                        if idx >= last_idx:
                            fallback_stable_fingerprints.pop(norm_src, None)
                            continue
                        has_nonempty_successor = any(
                            next_size > 0 for _, _, _, next_size, _ in media_files[idx + 1:]
                        )
                        if not has_nonempty_successor:
                            fallback_stable_fingerprints.pop(norm_src, None)
                            continue
                        fingerprint = (size, mtime_ns)
                        if fallback_stable_fingerprints.get(norm_src) != fingerprint:
                            fallback_stable_fingerprints[norm_src] = fingerprint
                            continue

                base_name = _render_base_name(session_base_name, ts=seg_ts)
                try:
                    dst = _publish_mesio_file(src_path, base_name, ext, '.')
                except OSError as e:
                    if _is_disk_full_error(e):
                        self._disk_full_triggered = True
                        logger.error(f"{self.plugin_msg}: 移出 mesio 分段遇到磁盘写满 ({src_path}): {e}")
                        closed_event.set()
                    else:
                        logger.warning(f"{self.plugin_msg}: 移出 mesio 分段失败 ({src_path}): {e}")
                    continue
                seg_start_times.pop(norm_src, None)
                fallback_stable_fingerprints.pop(norm_src, None)
                self.__download_segment_callback(dst)
                moved_count += 1

            for stale_path in list(fallback_stable_fingerprints):
                if stale_path not in active_norm_paths:
                    fallback_stable_fingerprints.pop(stale_path, None)
            return moved_count

        def _has_nonempty_session_media() -> bool:
            return any(size > 0 for _, _, _, size in _list_sorted_mesio_media(session_tmp_dir))

        graceful_stop_sent = False

        def _send_graceful_stop():
            nonlocal graceful_stop_sent
            if proc is None:
                return
            with log_lock:
                if graceful_stop_sent:
                    return
                graceful_stop_sent = True
            try:
                if os.name == 'nt':
                    proc.send_signal(getattr(signal, 'CTRL_BREAK_EVENT', 1))
                else:
                    proc.send_signal(signal.SIGTERM)
            except ProcessLookupError:
                pass
            except OSError as e:
                logger.debug(f"{self.plugin_msg}: 发送 mesio 优雅停机信号失败，尝试 terminate 兜底: {e}")
                try:
                    proc.terminate()
                except OSError:
                    pass

        popen_kwargs = {
            'stdin': subprocess.DEVNULL,
            'stdout': subprocess.PIPE,
            'stderr': subprocess.STDOUT,
        }
        if os.name == 'nt':
            popen_kwargs['creationflags'] = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0x00000200)
        preexec_fn = _build_pdeathsig_preexec_fn()
        if preexec_fn is not None:
            popen_kwargs['preexec_fn'] = preexec_fn

        try:
            try:
                proc = subprocess.Popen(cmd, **popen_kwargs)
            except OSError as e:
                logger.error(f"{self.plugin_msg}: 启动 mesio 进程失败: {e}")
                proc = None

            if proc is not None:
                self._register_proc(proc, graceful_stop=_send_graceful_stop, wake_event=closed_event)
                proc_pid = getattr(proc, 'pid', None)
                _write_mesio_log(self.plugin_msg, f"启动 mesio 录制进程 (pid={proc_pid})")
                if isinstance(proc_pid, int) and not isinstance(proc_pid, bool) and proc_pid > 0:
                    session_meta['pid'] = proc_pid
                    try:
                        _write_mesio_meta(meta_path, session_meta)
                    except OSError as e:
                        if _is_disk_full_error(e):
                            self._disk_full_triggered = True
                        logger.warning(f"{self.plugin_msg}: 更新 mesio 进程 PID 元数据失败: {e}")

                if proc.stdout is not None:
                    log_thread = threading.Thread(
                        target=_read_stdout,
                        daemon=True,
                        name=f"mesio_log_{self.database_row_id}_{os.getpid()}",
                    )
                    log_thread.start()

                while True:
                    if not stop_requested and not self._stop_event.is_set() and not self._disk_full_triggered:
                        poll_wait = _MESIO_POLL_INTERVAL
                        if stall_timeout_sec > 0:
                            poll_wait = min(_MESIO_POLL_INTERVAL, max(0.02, stall_timeout_sec / 4.0))
                        closed_event.wait(timeout=poll_wait)
                    elif stop_requested:
                        closed_event.wait(timeout=0.2)
                    closed_event.clear()

                    exited = proc.poll() is not None
                    moved = _flush_closed_segments(final=exited)
                    segments_moved += moved

                    cur_tmp_bytes = sum(size for _, _, _, size in _list_sorted_mesio_media(session_tmp_dir))
                    prev_moved, prev_bytes = last_progress_state
                    if segments_moved > prev_moved or cur_tmp_bytes > prev_bytes:
                        last_progress_ts = time.monotonic()
                        last_progress_state = (segments_moved, cur_tmp_bytes)

                    if not exited and not stop_requested:
                        if self._disk_full_triggered:
                            logger.error(f"{self.plugin_msg}: 检测到磁盘写满，通知 mesio 立即停止以止损")
                            stop_requested = True
                            stop_deadline = time.monotonic() + 15.0
                            _send_graceful_stop()
                        elif self._stop_event.is_set():
                            logger.info(f"{self.plugin_msg}: 收到主动停止信号，通知 mesio 优雅停止")
                            stop_requested = True
                            stop_deadline = time.monotonic() + 15.0
                            _send_graceful_stop()

                        if not stop_requested and (moved > 0 or _has_nonempty_session_media()):
                            low_disk = _get_low_disk_soft_info(self.plugin_msg)
                            if low_disk is not None:
                                free_gb, disk_upload_threshold_gb = low_disk
                                logger.warning(
                                    f"{self.plugin_msg}: 磁盘剩余空间 ({free_gb:.2f} GB) 低于软水位阈值 ({disk_upload_threshold_gb} GB)，"
                                    f"通知 mesio 优雅停止当前录制以立即触发上传与清理"
                                )
                                self._mesio_soft_triggered = True
                                stop_requested = True
                                stop_deadline = time.monotonic() + 15.0
                                _send_graceful_stop()

                        if not stop_requested and self.time_range and not check_timerange(self.fname, url=self.url, fallback_time_range=self.time_range):
                            logger.info(f"{self.plugin_msg}: 超出录制时间范围，通知 mesio 优雅停止")
                            stopped_by_timerange = True
                            stop_requested = True
                            stop_deadline = time.monotonic() + 15.0
                            _send_graceful_stop()

                        if not stop_requested and stall_timeout_sec > 0 and (time.monotonic() - last_progress_ts) >= stall_timeout_sec:
                            logger.warning(
                                f"{self.plugin_msg}: mesio 录制流疑似假死/黑洞流（连续 {stall_timeout_sec:g}s 无新分段且临时目录无字节增长），触发优雅停机以重连"
                            )
                            stalled_triggered = True
                            stop_requested = True
                            stop_deadline = time.monotonic() + 15.0
                            _send_graceful_stop()

                    if stop_requested and not exited and time.monotonic() >= stop_deadline:
                        logger.warning(f"{self.plugin_msg}: mesio 优雅停机超时 (15s)，强制结束进程")
                        try:
                            proc.kill()
                        except OSError:
                            pass
                        try:
                            proc.wait(timeout=5)
                        except Exception:
                            pass
                        break

                    if exited:
                        break
        finally:
            if proc is not None:
                try:
                    try:
                        if proc.poll() is None:
                            proc.terminate()
                            try:
                                proc.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                proc.wait(timeout=5)
                        else:
                            proc.wait(timeout=1)
                    except Exception:
                        pass
                finally:
                    self._unregister_proc(proc)
                if log_thread is not None and log_thread.is_alive():
                    log_thread.join(timeout=3)
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except Exception:
                        pass

            segments_moved += _flush_closed_segments(final=True)

            try:
                remaining_files = [name for name in os.listdir(session_tmp_dir) if name != '.meta.json']
            except OSError:
                remaining_files = []
            if not remaining_files and os.path.isfile(meta_path):
                try:
                    os.remove(meta_path)
                except OSError:
                    pass
            try:
                os.rmdir(session_tmp_dir)
            except OSError:
                pass
            try:
                os.rmdir('.mesio_tmp')
            except OSError:
                pass

        if self._disk_full_triggered:
            return False

        if self._stop_event.is_set():
            return False

        if proc is None:
            if shutil.which("ffmpeg"):
                return self.ffmpeg_download()
            return False

        with log_lock:
            tail_log = '\n'.join(recent_lines)

        _write_mesio_log(
            self.plugin_msg,
            f"mesio 录制进程退出 (returncode={proc.returncode}, segments_moved={segments_moved})",
        )

        if stalled_triggered:
            return False

        if proc.returncode == 2 and segments_moved == 0:
            logger.error(f"{self.plugin_msg}: mesio 参数不兼容或启动失败 (exit code 2)，最近日志:\n{tail_log}")
            if shutil.which("ffmpeg"):
                return self.ffmpeg_download()
            return False

        if stopped_by_timerange:
            if not self._mesio_soft_triggered and _get_low_disk_soft_info(self.plugin_msg) is not None:
                self._mesio_soft_triggered = True
            return False

        if segments_moved == 0:
            logger.warning(
                f"{self.plugin_msg}: mesio 退出 (returncode={proc.returncode}) 且未产出有效分段，最近日志:\n{tail_log}"
            )
            return False

        return True

    def _finalize_ffmpeg_segment(self, part_path: str, final_path: str):
        renamed = False
        try:
            _rename_with_retry(part_path, final_path)
            logger.info(f'更名 {part_path} 为 {final_path}')
            renamed = True
        except Exception as e:
            if _is_disk_full_error(e):
                self._disk_full_triggered = True
            logger.error(f'更名 {part_path} 为 {final_path} 失败', exc_info=True)
        if renamed:
            self.__download_segment_callback(final_path)
        elif self.database_row_id and os.path.isfile(part_path):
            try:
                with SessionLocal() as db:
                    update_file_list(db, self.database_row_id, final_path)
            except Exception as e:
                if _is_disk_full_error(e):
                    self._disk_full_triggered = True
                logger.warning(f'{self.plugin_msg}: 兜底登记分段到数据库失败 ({final_path})', exc_info=True)

    def __download_segment_callback(self, file_name: str):
        """
        分段后触发返回含后戳的文件名
        """
        exclude_ext_file_name = os.path.splitext(file_name)[0]
        danmaku_file_name = os.path.splitext(file_name)[0] + '.xml'
        if self.danmaku:
            self.danmaku.save(danmaku_file_name)

        # 将文件名和直播标题存储到数据库
        try:
            with SessionLocal() as db:
                update_file_list(db, self.database_row_id, file_name)
        except Exception as e:
            if _is_disk_full_error(e):
                self._disk_full_triggered = True
            logger.warning(f'{self.plugin_msg}: 登记分段到数据库失败 ({file_name})', exc_info=True)

        if self.segment_processor:
            def x():
                try:
                    if not self.segment_processor_parallel and prev_thread:
                        prev_thread.join()
                    from biliup.common.tools import processor
                    data = os.path.abspath(file_name)
                    if os.path.exists(danmaku_file_name):
                        data += f'\n{os.path.abspath(danmaku_file_name)}'
                    processor(self.segment_processor, data)
                except:
                    logger.warning(f'{self.plugin_msg}: 执行后处理失败', exc_info=True)

            thread = threading.Thread(target=x, daemon=True, name=f"segment_processor_{exclude_ext_file_name}")
            prev_thread = self.segment_processor_thread[-1] if self.segment_processor_thread else None
            self.segment_processor_thread.append(thread)
            thread.start()

    def download_success_callback(self):
        pass

    def run(self):
        self._retryable_failure = False
        self._did_download_in_run = False
        self._disk_full_triggered = False
        try:
            if self._stop_event.is_set():
                return False
            if not asyncio.run_coroutine_threadsafe(self.acheck_stream(), loop).result() or not self.should_record():
                if self._stop_event.is_set() or getattr(self, '_disk_full_triggered', False):
                    self._retryable_failure = False
                return False
            if self._stop_event.is_set():
                return False
            with SessionLocal() as db:
                update_room_title(db, self.database_row_id, self.room_title)
            self.danmaku_init()
            if self.danmaku and not self._stop_event.is_set():
                self.danmaku.start()
            if self._stop_event.is_set():
                return False
            self._last_effective_segment_sec = None
            self._did_download_in_run = True
            retval = self.download()
            if getattr(self, '_disk_full_triggered', False) or self._stop_event.is_set():
                self._retryable_failure = False
                return False
            if not retval and not getattr(self, '_mesio_soft_triggered', False) and self.should_record():
                self.raw_stream_url = None
                self._retryable_failure = True
            return retval
        except Exception as exc:
            if _is_disk_full_error(exc):
                self._disk_full_triggered = True
                self._retryable_failure = False
                logger.error(f"{self.plugin_msg}: 录制运行阶段捕获磁盘写满异常 ({exc})，立即止损")
                return False
            raise
        finally:
            dm = self.danmaku
            if dm is not None:
                try:
                    dm.stop()
                finally:
                    self.danmaku = None
            if getattr(self, '_disk_full_triggered', False) or self._stop_event.is_set():
                self._retryable_failure = False
                self.on_non_upstream_abort()

    def start(self):
        logger.info(f"{self.plugin_msg}: 开始下载")
        # 开始时间
        start_time = time.localtime()
        # 结束时间
        end_time = None

        with SessionLocal() as db:
            self.database_row_id = add_stream_info(db, self.fname, self.url, start_time)  # 返回数据库中此行记录的 id
        ret = True
        disk_soft_triggered = False
        consecutive_failures = 0
        raw_retry_max = config.get('in_session_retry_max', 4)
        try:
            in_session_retry_max = max(0, int(4 if raw_retry_max in (None, '') else raw_retry_max))
        except (ValueError, TypeError):
            in_session_retry_max = 4
        retry_backoffs = (5, 10, 15, 20)
        self._retryable_failure = False
        self._did_download_in_run = False
        self._skip_penalty_update = False
        self._disk_full_triggered = False

        while True:
            if self._stop_event.is_set():
                break
            self._retryable_failure = False
            self._did_download_in_run = False
            self._disk_full_triggered = False
            # 下载结果
            try:
                ret = self.run()
            except (KeyboardInterrupt, SystemExit):
                raise
            except BaseException as exc:
                logger.warning(f"{self.plugin_msg}: 下载失败", exc_info=True)
                if _is_disk_full_error(exc):
                    self._disk_full_triggered = True
                ret = False
            finally:
                self.close()

            if ret or getattr(self, '_did_download_in_run', False):
                # 最后一次下载完成时间
                end_time = time.localtime()

            if getattr(self, '_disk_full_triggered', False):
                self._retryable_failure = False
                self.on_non_upstream_abort()
                _trigger_disk_full_cooldown()
                try:
                    from biliup.common.notify import send_notification
                    send_notification(
                        title=f"biliup 磁盘写满告警: {self.fname}",
                        content=(
                            f"主播: {self.fname}\nURL: {self.url}\n"
                            f"录制过程中遇到磁盘空间不足或单文件大小受限（ENOSPC/EFBIG），"
                            f"已立即停止录制并触发已有分段上传清理。"
                        ),
                        streamer_name=self.fname,
                        error_type="disk_full_write_error",
                    )
                except Exception:
                    logger.debug(f"{self.plugin_msg}: 发送磁盘写满告警失败", exc_info=True)
                disk_soft_triggered = True
                break

            if self._stop_event.is_set():
                break

            if ret:
                consecutive_failures = 0
                self._skip_penalty_update = False
                # 下载模式跳过下播延迟检测
                if self.is_download:
                    break
                # 每段录制完成后、进入下一轮循环前，检测磁盘软水位
                if getattr(self, '_mesio_soft_triggered', False):
                    disk_soft_triggered = True
                    break
                low_disk = _get_low_disk_soft_info(self.plugin_msg)
                if low_disk is not None:
                    free_gb, disk_upload_threshold_gb = low_disk
                    logger.warning(
                        f"{self.plugin_msg}: 磁盘剩余空间 ({free_gb:.2f} GB) 低于软水位阈值 ({disk_upload_threshold_gb} GB)，"
                        f"提前结束本轮录制会话以立即触发上传与清理"
                    )
                    disk_soft_triggered = True
                    break
                continue

            # 下载模式跳过下播延迟检测
            if self.is_download:
                break
            if getattr(self, '_mesio_soft_triggered', False):
                disk_soft_triggered = True
                break
            if not getattr(self, '_retryable_failure', False) or not self.should_record():
                break

            consecutive_failures += 1
            if consecutive_failures > in_session_retry_max:
                logger.warning(
                    f"{self.plugin_msg}: 会话内连续重连失败已达上限 ({in_session_retry_max} 次)，结束本轮录制"
                )
                break

            backoff = retry_backoffs[min(consecutive_failures - 1, len(retry_backoffs) - 1)]
            self._skip_penalty_update = not getattr(self, '_did_download_in_run', False)
            logger.warning(
                f"{self.plugin_msg}: 检测到可恢复异常/瞬时断流，将在 {backoff} 秒后进行会话内第 {consecutive_failures}/{in_session_retry_max} 次重试..."
            )
            if self._stop_event.wait(backoff):
                self._retryable_failure = False
                break

        if not getattr(self, '_disk_full_triggered', False) and not self._stop_event.is_set():
            self.download_cover(
                time.strftime(self.gen_download_filename().encode("unicode-escape").decode(), end_time if end_time else time.localtime()
                              ).encode().decode("unicode-escape"))
        # 更新数据库中封面存储路径
        with SessionLocal() as db:
            update_cover_path(db, self.database_row_id, self.live_cover_path)

        for thread in self.segment_processor_thread:
            if thread.is_alive():
                logger.info(f'{self.plugin_msg}: 等待分段后处理完成 - {thread.name}')
                thread.join()
        if (self.is_download and ret) or not self.is_download:
            self.download_success_callback()
        # self.segment_processor_thread
        logger.info(f'{self.plugin_msg}: 退出下载')

        if str(self.database_row_id) in context["sync_downloader_map"]:
            context["sync_downloader_map"].pop(str(self.database_row_id))
            logger.info(f"{self.plugin_msg} {self.database_row_id}: 从同步下载器列表中移除")

        stream_info = {
            'name': self.fname,
            'url': self.url,
            'title': self.room_title,
            'date': start_time,
            'end_time': end_time if end_time else time.localtime(),
            'live_cover_path': self.live_cover_path,
            'is_download': self.is_download,
            'platform': self.platform,
            'disk_soft_triggered': disk_soft_triggered,
        }
        return stream_info

    def download_cover(self, fmtname):
        # 获取封面
        if self.use_live_cover and self.live_cover_url is not None:
            try:
                safe_dir_fname = _sanitize_filename_chars(str(self.fname or 'streamer'), strip_edges=True)
                safe_dir_fname = _truncate_utf8_bytes(safe_dir_fname, MAX_FILENAME_BODY_BYTES).strip().rstrip('.').strip() or 'streamer'
                save_dir = f'cover/{self.__class__.__name__}/{safe_dir_fname}/'
                if not os.path.exists(save_dir):
                    os.makedirs(save_dir)

                url_path = urlparse(self.live_cover_url).path
                suffix = None
                if '.jpg' in url_path:
                    suffix = 'jpg'
                elif '.png' in url_path:
                    suffix = 'png'
                elif '.webp' in url_path:
                    suffix = 'webp'

                if suffix:
                    safe_fmtname = _sanitize_filename_chars(str(fmtname or 'cover'), strip_edges=True)
                    safe_fmtname = _truncate_preserving_timestamp_and_tail(
                        safe_fmtname, MAX_FILENAME_BODY_BYTES, preserve_percent_pairs=False
                    ).strip().rstrip('.').strip() or 'cover'
                    live_cover_path = f'{save_dir}{safe_fmtname}.{suffix}'
                    if os.path.exists(live_cover_path):
                        self.live_cover_path = live_cover_path
                    else:
                        response = requests.get(self.live_cover_url, headers=self.fake_headers, timeout=30)
                        with open(live_cover_path, 'wb') as f:
                            f.write(response.content)

                    if suffix == 'webp':
                        jpg_cover_path = f'{save_dir}{safe_fmtname}.jpg'
                        with Image.open(live_cover_path) as img:
                            img = img.convert('RGB')
                            img.save(jpg_cover_path, format='JPEG')
                        os.remove(live_cover_path)
                        live_cover_path = jpg_cover_path

                    self.live_cover_path = live_cover_path
                    logger.info(
                        f'{self.plugin_msg}: 封面下载成功，路径：{os.path.abspath(self.live_cover_path)}')
                else:
                    logger.warning(
                        f'{self.plugin_msg}: 封面为不支持的格式：{self.live_cover_url}')
            except:
                logger.exception(f'{self.plugin_msg}: 封面下载失败')

    async def acheck_url_healthy(self, url):
        probe_timeout = httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0)

        async def __client_get(url, stream: bool = False):
            request_headers = self.stream_headers.copy()
            self.update_headers(request_headers)
            if stream:
                async with client.stream("GET", url, timeout=probe_timeout, follow_redirects=False, headers=request_headers) as response:
                    pass
            else:
                response = await client.get(url, timeout=probe_timeout, headers=request_headers)
            if response.status_code not in (301, 302, 303, 307, 308):
                response.raise_for_status()
            return response

        try:
            if '.m3u8' in url:
                r = await __client_get(url)
                location = r.headers.get('Location') or r.headers.get('location')
                if r.status_code in (301, 302, 303, 307, 308) and location:
                    url = urljoin(url, location)
                    logger.info(f'{self.plugin_msg}: stream url: {url}')
                    r = await __client_get(url)
                effective_url = str(getattr(r, 'url', None) or url)
                import m3u8
                m3u8_obj = m3u8.loads(r.text, uri=effective_url)
                if m3u8_obj.is_variant and m3u8_obj.playlists:
                    url = urljoin(effective_url, m3u8_obj.playlists[0].uri)
                    logger.info(f'{self.plugin_msg}: stream url: {url}')
                    r = await __client_get(url)
            else:  # 处理 Flv
                r = await __client_get(url, stream=True)
                for _ in range(5):
                    location = r.headers.get('Location') or r.headers.get('location')
                    if r.status_code in (301, 302, 303, 307, 308) and location:
                        url = urljoin(url, location)
                        # logger.info(f'{self.plugin_msg}: stream url: {url}')
                        # url = self.replace_url(url)
                        logger.info(f'{self.plugin_msg}: stream url: {url}')
                        r = await __client_get(url, stream=True)
                    else:
                        break
            if r.status_code == 200:
                return url
        except HTTPStatusError as e:
            logger.debug(f'{self.plugin_msg}: url {url}: status_code-{e.response.status_code}')
        except:
            logger.debug(f'{self.plugin_msg}: url {url}: ', exc_info=True)
        return None

    def gen_download_filename(self, is_fmt=False):
        suffix_str = str(getattr(self, 'suffix', None) or 'flv')
        reserved_tail = max(15, len(f'.{suffix_str}.part'.encode('utf-8')) + 8)
        max_body_bytes = max(32, min(MAX_FILENAME_BODY_BYTES, MAX_FILENAME_BYTES - reserved_tail))

        raw_fname = str(self.fname or '')
        raw_title = str(self.room_title or '')

        def _render_tpl(fname_val: str, title_val: str) -> str:
            safe_f = fname_val.replace('%', '%%')
            safe_t = title_val.replace('%', '%%')
            if self.filename_prefix:  # 判断是否存在自定义录播命名设置
                return (
                    self.filename_prefix.format(streamer=safe_f, title=safe_t)
                    .encode('unicode-escape')
                    .decode()
                ).encode().decode('unicode-escape')
            return f'{safe_f}%Y-%m-%dT%H_%M_%S'

        filename = get_valid_filename(_render_tpl(raw_fname, raw_title))
        sample_rendered = _estimate_strftime_rendered(filename)
        tmpl_bytes = len(filename.encode('utf-8'))
        rendered_bytes = len(sample_rendered.encode('utf-8'))

        if (rendered_bytes > max_body_bytes or (not is_fmt and tmpl_bytes > max_body_bytes)) and self.filename_prefix and '{title}' in self.filename_prefix:
            base_clean = _sanitize_filename_chars(_render_tpl(raw_fname, ''), strip_edges=True)
            base_rendered = _estimate_strftime_rendered(base_clean) if base_clean else ''
            budget_rendered = max(0, max_body_bytes - len(base_rendered.encode('utf-8')))
            budget_template = max(0, max_body_bytes - len(base_clean.encode('utf-8')))
            slots = self.filename_prefix.count('{title}')
            if slots > 1:
                budget_rendered //= slots
                budget_template //= slots
            clean_title = _sanitize_filename_chars(raw_title, strip_edges=True)
            effective_budget_tmpl = budget_template if not is_fmt else max(budget_template, budget_rendered * 2)
            compressed_title = _fit_title_to_byte_budget(clean_title, budget_rendered, effective_budget_tmpl)
            filename = get_valid_filename(_render_tpl(raw_fname, compressed_title))
            sample_rendered = _estimate_strftime_rendered(filename)

        if is_fmt:
            file_time = time.time()
            last_fmt = None
            fmt_file_name = filename
            for _ in range(60):
                raw_fmt = _safe_strftime_value(filename, time.localtime(file_time))
                raw_fmt = _sanitize_filename_chars(raw_fmt, strip_edges=True) or raw_fmt.strip()
                fmt_file_name = _truncate_preserving_timestamp_and_tail(
                    raw_fmt,
                    max_body_bytes,
                    preserve_percent_pairs=False,
                ).strip().rstrip('.').strip()
                if fmt_file_name in {'', '.', '..'}:
                    fmt_file_name = 'record'
                if not (
                    os.path.exists(f"{fmt_file_name}.{self.suffix}")
                    or os.path.exists(f"{fmt_file_name}.{self.suffix}.part")
                ):
                    return fmt_file_name
                if fmt_file_name == last_fmt:
                    break
                last_fmt = fmt_file_name
                file_time += 1
            base_fmt = last_fmt or fmt_file_name
            max_with_dedup = max(32, MAX_FILENAME_BYTES - len(f'.{suffix_str}.part'.encode('utf-8')))
            for idx in itertools.count(1):
                dedup_suffix = f"_p{idx:03d}"
                candidate = f"{base_fmt}{dedup_suffix}"
                if len(candidate.encode('utf-8')) > max_with_dedup:
                    candidate = _truncate_preserving_timestamp_and_tail(
                        base_fmt,
                        max_with_dedup,
                        tail=dedup_suffix,
                        preserve_percent_pairs=False,
                    )
                if not (
                    os.path.exists(f"{candidate}.{self.suffix}")
                    or os.path.exists(f"{candidate}.{self.suffix}.part")
                ):
                    return candidate
        else:
            expansion_margin = max(0, len(sample_rendered.encode('utf-8')) - len(filename.encode('utf-8')))
            target_tmpl_bytes = max(16, max_body_bytes - expansion_margin)
            if len(filename.encode('utf-8')) > target_tmpl_bytes:
                filename = _truncate_preserving_timestamp_and_tail(
                    filename,
                    target_tmpl_bytes,
                    preserve_percent_pairs=True,
                ).strip().rstrip('.').strip()
                if filename in {'', '.', '..'}:
                    raise RuntimeError("Could not derive file name from '%s'" % raw_fname)
            return filename

    def update_headers(self, headers):
        pass

    @staticmethod
    def download_file_rename(old_file_name, file_name) -> bool:
        try:
            _rename_with_retry(old_file_name, file_name)
            logger.info(f'更名 {old_file_name} 为 {file_name}')
            return True
        except Exception:
            logger.error(f'更名 {old_file_name} 为 {file_name} 失败', exc_info=True)
            return False

    def danmaku_init(self):
        pass

    def close(self):
        pass


def stream_gears_download(url, headers, file_name, segment_time=None, file_size=None,
                          file_name_callback: Callable[[str], None] = None):

    segment = stream_gears.PySegment()
    if segment_time:
        if isinstance(segment_time, int) and not isinstance(segment_time, bool):
            segment.time = segment_time
        elif isinstance(segment_time, str) and segment_time.strip().isascii() and segment_time.strip().isdigit():
            segment.time = int(segment_time.strip())
        else:
            seg_time = str(segment_time).split(':')
            # print(int(seg_time[0]) * 60 * 60 + int(seg_time[1]) * 60 + int(seg_time[2]))
            segment.time = int(seg_time[0]) * 60 * 60 + int(seg_time[1]) * 60 + int(seg_time[2])
    if file_size:
        segment.size = file_size
    if file_size is None and segment_time is None:
        segment.size = 8 * 1024 * 1024 * 1024
    # FIXME: 下载时如出现403，这里不会回到上层方法获取新链接
    if file_name_callback:
        stream_gears.download_with_callback(
            url,
            headers,
            file_name,
            segment,
            file_name_callback
        )
    else:
        stream_gears.download(
            url,
            headers,
            file_name,
            segment,
        )


def sync_download(stream_url, headers, segment_duration=60, max_file_size=100, output_prefix="segment", stream_info=None, file_name_callback: Callable[[str], None] = None, database_row_id=0, abort_event: Optional[threading.Event] = None, register_proc=None, unregister_proc=None):
    logger.info(f"启动同步下载器 max_file_size {max_file_size}MB")
    video_queue = queue.SimpleQueue()

    def upload(video_queue, stream_info, stop_event: threading.Event):
        with SessionLocal() as db:
            data = get_stream_info(db, f"{stream_info['name']}")
        data = {**data, "name": stream_info['name']}
        if "title" not in data:
            data["title"] = stream_info.get("title", "")
        # 使用 fmt_title_and_desc 生成格式化后的标题和简介
        # fmt_title_and_desc 返回 (data, context)，其中 context 中包含已格式化的 description
        data, context_fmt = fmt_title_and_desc(data)

        # 更新基本信息（含 format_title）
        stream_info.update(data)

        # 若存在格式化后的简介，将其写入 stream_info，保证后续上传时使用正确的简介
        if context_fmt.get('description'):
            stream_info['description'] = context_fmt['description']
        logger.info(f"stream_info: {stream_info}")
        # 获取 BiliWebAsync.__init__ 的参数名
        init_params = inspect.signature(BiliWebAsync.__init__).parameters
        # 过滤 info 中的无关键
        filtered_info = {key: value for key, value in stream_info.items() if key in init_params}

        filtered_info['submit_api'] = config.get('submit_api')
        filtered_info['lines'] = config.get('lines', 'AUTO')
        # 映射 'uploader' 到 'principal'
        filtered_info['principal'] = ""
        filtered_info["data"] = stream_info
        uploader = BiliWebAsync(**filtered_info, video_queue=video_queue)
        uploader.upload(total_size=max_file_size * 1024 * 1024,
                        stop_event=stop_event, output_prefix=output_prefix,
                        file_name_callback=file_name_callback, database_row_id=database_row_id,
                        abort_event=abort_event)
        # print("上传器结束")
        logger.info(f"{stream_info['name']} 上传器结束")
        # video_queue = queue.SimpleQueue()

    downloader = SyncDownloader(stream_url, headers, segment_duration, max_file_size, output_prefix, video_queue,
                                abort_event=abort_event, register_proc=register_proc, unregister_proc=unregister_proc)

    # 启动上传器
    upload_thread = threading.Thread(target=upload, args=(video_queue, stream_info, downloader.stop_event), daemon=True)
    upload_thread.start()

    sync_ok = downloader.run()
    logger.info(f"{stream_info['name']} 下载器结束")
    return bool(sync_ok)


def get_valid_filename(name):
    """
    Return the given string converted to a string that can be used for a clean
    filename. Normalize control whitespace to spaces, collapse runs of spaces,
    strip leading/trailing spaces and trailing dots, and remove unsupported characters.
    >>> get_valid_filename("{self.fname}%Y-%m-%dT%H_%M_%S")
    '{self.fname}%Y-%m-%dT%H_%M_%S'
    """
    s = _sanitize_filename_chars(name, strip_edges=True)
    if s in {"", ".", ".."}:
        raise RuntimeError("Could not derive file name from '%s'" % name)
    return s


def get_duration(segment_time_str, time_range_str):
    """
    计算当前时间到给定结束时间的时差
    如果计算的时差大于segment_time，则返回segment_time。
    """
    try:
        time_range = json.loads(time_range_str)
        if not isinstance(time_range, (list, tuple)) or len(time_range) != 2:
            return segment_time_str
        end_dt = datetime.fromisoformat(time_range[1].replace('Z', '+00:00'))
        if end_dt.tzinfo is not None:
            end_time = end_dt.astimezone(timezone.utc).time()
            now = datetime.now(timezone.utc).time()
            now_sec = now.hour * 3600 + now.minute * 60 + now.second
            end_sec = end_time.hour * 3600 + end_time.minute * 60 + end_time.second
            diff = end_sec - now_sec if end_sec >= now_sec else (24 * 3600 - now_sec + end_sec)
        else:
            now_local = datetime.now().astimezone()
            end_time = end_dt.time()
            now_clock = (now_local.hour, now_local.minute, now_local.second)
            end_clock = (end_time.hour, end_time.minute, end_time.second)
            target_date = now_local.date() if end_clock >= now_clock else (now_local.date() + timedelta(days=1))
            end_local = datetime.combine(target_date, end_time).astimezone()
            diff = int((end_local.astimezone(timezone.utc) - now_local.astimezone(timezone.utc)).total_seconds())
    except Exception as e:
        return segment_time_str

    if diff <= 0:
        diff = 1

    segment_sec = _parse_recheck_duration_seconds(segment_time_str)

    if segment_sec is not None and segment_sec > 0 and diff > segment_sec:
        if isinstance(segment_time_str, str):
            return segment_time_str.strip()
        return f"{segment_sec // 3600:02}:{(segment_sec % 3600) // 60:02}:{segment_sec % 60:02}"

    hours = diff // 3600
    minutes = (diff % 3600) // 60
    seconds = diff % 60

    return f"{hours:02}:{minutes:02}:{seconds:02}"


class BatchCheck(ABC):
    @staticmethod
    @abstractmethod
    async def abatch_check(check_urls: List[str]) -> AsyncGenerator[str, None]:
        """
        批量检测直播或下载状态
        返回的是url_list
        """
