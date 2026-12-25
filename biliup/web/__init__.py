import asyncio
import atexit
import contextlib
import errno
import hashlib
import hmac
import math
import secrets
import socket
import json
import multiprocessing
import os
import pathlib
import re
import sys
import concurrent.futures
import tempfile
import threading
import time
from typing import Optional

import copy
import aiohttp_cors
import requests
import stream_gears
from aiohttp import web, ClientTimeout, WSCloseCode
from aiohttp.client import ClientSession
from sqlalchemy import select, update
from sqlalchemy.exc import (
    NoResultFound,
    MultipleResultsFound,
    IntegrityError,
    DataError,
    ProgrammingError,
    InterfaceError,
)
from urllib.parse import urlparse

import biliup.common.reload
from biliup.common.notify import (
    is_notify_enabled_value,
    parse_smtp_config,
    send_test_email,
)
from biliup.common.title_translate import (
    MAX_TIMEOUT as _TITLE_TRANSLATE_MAX_TIMEOUT,
    MIN_TIMEOUT as _TITLE_TRANSLATE_MIN_TIMEOUT,
    TITLE_TRANSLATE_CONFIG_KEYS as _TITLE_TRANSLATE_CONFIG_KEYS,
    VALID_MODES as _TITLE_TRANSLATE_VALID_MODES,
    fetch_upstream_models,
    is_masked_api_key,
    normalize_api_base,
    parse_bool_flag,
    redact_title_translate_api_key,
    restore_masked_api_key,
    same_api_origin,
    test_title_translate,
)
from biliup.config import (
    config,
    DumpPathError,
    resolve_safe_dump_path,
    resolve_safe_workspace_path,
    _has_symlink_component,
)
from biliup.plugins.bili_webup import BiliBili, Data
from .aiohttp_basicauth_middleware import basic_auth_middleware, check_access
from biliup.database.db import SessionLocal
from biliup.database.models import UploadStreamers, LiveStreamers, Configuration, StreamerInfo
from ..app import logger

try:
    from importlib.resources import files
except ImportError:
    # Try backported to PY<37 `importlib_resources`.
    from importlib_resources import files

routes = web.RouteTableDef()

APP_PASSWORD_KEY = web.AppKey('password', Optional[str])
APP_STATIC_TOKEN_SECRET_KEY = web.AppKey('static_token_secret', bytes)
WS_LOGS_KEY = web.AppKey('ws_logs', set)

_BILI_REQUEST_TIMEOUT = (5, 15)
_pot_reconcile_rev = 0


@contextlib.contextmanager
def _bili_client(timeout=_BILI_REQUEST_TIMEOUT):
    """为单次请求创建独立 BiliBili 实例，并为 Session 出站请求设置默认连接/读超时"""
    with BiliBili(Data()) as bili:
        session = getattr(bili, '_BiliBili__session', None)
        orig_request = getattr(session, 'request', None)
        if callable(orig_request):
            def _timed_request(*args, **kwargs):
                if kwargs.get('timeout') is None:
                    kwargs['timeout'] = timeout
                return orig_request(*args, **kwargs)
            session.request = _timed_request
        yield bili


def _load_cookies_from_file(path: str) -> dict:
    """从 cookie 文件局部读取 cookies 字典，不污染全局 config.data['user']"""
    if not path or not os.path.isfile(path):
        raise FileNotFoundError(path)
    with open(path, encoding='utf-8') as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise ValueError(f"Invalid cookie file format: {path}")
    cookie_info = data.get("cookie_info")
    if not isinstance(cookie_info, dict):
        raise ValueError(f"Invalid cookie file format: {path}")
    cookie_list = cookie_info.get("cookies")
    if not isinstance(cookie_list, list):
        raise ValueError(f"Invalid cookie file format: {path}")
    cookies = {}
    for item in cookie_list:
        if not isinstance(item, dict):
            raise ValueError(f"Invalid cookie entry in {path}")
        name = item.get("name")
        value = item.get("value")
        if not isinstance(name, str) or not name or not isinstance(value, str):
            raise ValueError(f"Invalid cookie entry in {path}")
        cookies[name] = value
    return cookies

# 全局变量存储密码
GLOBAL_PASSWORD = None
MAX_PROXY_BODY_SIZE = 10 * 1024 * 1024  # 10 MB
STATIC_TOKEN_TTL_SECONDS = 86400  # 24 小时，避免观看超 2 小时录播拖进度条时 401 中断


def generate_static_token(secret: bytes, filename: str, ttl: int = STATIC_TOKEN_TTL_SECONDS) -> str:
    """生成绑定单文件与过期时间的短时 HMAC-SHA256 签名令牌"""
    exp = int(time.time()) + int(ttl)
    payload = f"{filename}:{exp}".encode('utf-8')
    sig = hmac.new(secret, payload, hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def verify_static_token(secret: bytes, filename: str, token: str) -> bool:
    """校验单文件短时签名令牌"""
    if not secret or not filename or not token or '.' not in token:
        return False
    exp_str, sig = token.split('.', 1)
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    payload = f"{filename}:{exp}".encode('utf-8')
    expected_sig = hmac.new(secret, payload, hashlib.sha256).hexdigest()
    try:
        return hmac.compare_digest(expected_sig.encode('utf-8'), sig.encode('utf-8'))
    except Exception:
        return False


def _validate_static_token(request: web.Request) -> bool:
    if request.method not in ('GET', 'HEAD') or not request.path.startswith('/static/'):
        return False
    filename = request.path[len('/static/'):]
    token = request.query.get('token', '')
    return verify_static_token(request.app.get(APP_STATIC_TOKEN_SECRET_KEY), filename, token)


_UNIX_SENSITIVE_PREFIXES = (
    '/etc/',
    '/proc/',
    '/sys/',
    '/dev/',
    '/boot/',
    '/bin/',
    '/sbin/',
    '/usr/',
    '/lib/',
    '/lib64/',
    '/run/',
    '/var/run/',
)
_WINDOWS_SENSITIVE_PREFIXES = (
    'windows/',
    'program files/',
    'program files (x86)/',
    'programdata/',
    'system volume information/',
    '$recycle.bin/',
)


def _is_sensitive_cookie_path(norm_path: str) -> bool:
    """检查规范化后的 Cookie 路径是否指向敏感系统目录（含无盘符 Windows 根路径）"""
    cleaned = norm_path[4:] if norm_path.startswith('//?/') else norm_path
    collapsed = re.sub(r'/+', '/', cleaned).lower()
    if collapsed.startswith(_UNIX_SENSITIVE_PREFIXES):
        return True
    if re.match(r'^[a-z]:/', collapsed) and collapsed[3:].startswith(_WINDOWS_SENSITIVE_PREFIXES):
        return True
    if collapsed.startswith('/') and collapsed[1:].startswith(_WINDOWS_SENSITIVE_PREFIXES):
        return True
    return False


_FORBIDDEN_FILENAME_CHARS = frozenset(':*?"<>|/\\')


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 or ch in '\u2028\u2029' for ch in value)


def _is_unset_config_val(val) -> bool:
    return val is None or (isinstance(val, str) and val == '')


def _seconds_to_hhmmss(total_sec: int) -> str:
    hours, rem = divmod(total_sec, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def _parse_ascii_int(stripped: str, field_name: str, msg: str) -> int:
    try:
        return int(stripped)
    except ValueError:
        raise web.HTTPBadRequest(text=msg)


def _validate_non_negative_int(val, field_name: str):
    if _is_unset_config_val(val):
        return val
    if isinstance(val, bool):
        raise web.HTTPBadRequest(text=f"{field_name} 不能为布尔值")
    if isinstance(val, int):
        if val < 0:
            raise web.HTTPBadRequest(text=f"{field_name} 不能为负数")
        return val
    if isinstance(val, str):
        stripped = val.strip()
        if stripped.isascii() and stripped.isdigit():
            return _parse_ascii_int(stripped, field_name, f"{field_name} 必须为非负整数")
    raise web.HTTPBadRequest(text=f"{field_name} 必须为非负整数")


def _validate_positive_int(val, field_name: str):
    if _is_unset_config_val(val):
        return val
    if isinstance(val, bool):
        raise web.HTTPBadRequest(text=f"{field_name} 不能为布尔值")
    if isinstance(val, int):
        if val <= 0:
            raise web.HTTPBadRequest(text=f"{field_name} 必须为正整数")
        return val
    if isinstance(val, str):
        stripped = val.strip()
        if stripped.isascii() and stripped.isdigit():
            ival = _parse_ascii_int(stripped, field_name, f"{field_name} 必须为正整数")
            if ival > 0:
                return ival
    raise web.HTTPBadRequest(text=f"{field_name} 必须为正整数")


def _validate_non_negative_number(val, field_name: str):
    if _is_unset_config_val(val):
        return val
    if isinstance(val, bool):
        raise web.HTTPBadRequest(text=f"{field_name} 不能为布尔值")
    if isinstance(val, int):
        if val < 0:
            raise web.HTTPBadRequest(text=f"{field_name} 必须为非负数值")
        return val
    if isinstance(val, float):
        if not math.isfinite(val) or val < 0:
            raise web.HTTPBadRequest(text=f"{field_name} 必须为非负数值")
        return val
    if isinstance(val, str):
        stripped = val.strip()
        if stripped:
            if stripped.isascii() and stripped.isdigit():
                return _parse_ascii_int(stripped, field_name, f"{field_name} 必须为非负数值")
            try:
                num = float(stripped)
            except (ValueError, OverflowError):
                num = None
            if num is not None and math.isfinite(num) and num >= 0:
                return num
    raise web.HTTPBadRequest(text=f"{field_name} 必须为非负数值")


def _validate_positive_number(val, field_name: str):
    if _is_unset_config_val(val):
        return val
    if isinstance(val, bool):
        raise web.HTTPBadRequest(text=f"{field_name} 不能为布尔值")
    if isinstance(val, int):
        if val <= 0:
            raise web.HTTPBadRequest(text=f"{field_name} 必须为正数")
        return val
    if isinstance(val, float):
        if not math.isfinite(val) or val <= 0:
            raise web.HTTPBadRequest(text=f"{field_name} 必须为正数")
        return val
    if isinstance(val, str):
        stripped = val.strip()
        if stripped:
            if stripped.isascii() and stripped.isdigit():
                ival = _parse_ascii_int(stripped, field_name, f"{field_name} 必须为正数")
                if ival > 0:
                    return ival
                raise web.HTTPBadRequest(text=f"{field_name} 必须为正数")
            try:
                num = float(stripped)
            except (ValueError, OverflowError):
                num = None
            if num is not None and math.isfinite(num) and num > 0:
                return num
    raise web.HTTPBadRequest(text=f"{field_name} 必须为正数")


def _validate_segment_time(val, field_name: str = 'segment_time'):
    err_msg = f"{field_name} 格式无效，应为 HH:MM:SS（分/秒 00-59 且总时长 > 0）或正整数秒"
    if _is_unset_config_val(val):
        return val
    if isinstance(val, bool):
        raise web.HTTPBadRequest(text=f"{field_name} 不能为布尔值")
    if isinstance(val, int):
        if val > 0:
            return _seconds_to_hhmmss(val)
        raise web.HTTPBadRequest(text=f"{field_name} 必须大于 0")
    if isinstance(val, str):
        stripped = val.strip()
        if stripped.isascii() and stripped.isdigit():
            total_sec = _parse_ascii_int(stripped, field_name, err_msg)
            if total_sec > 0:
                return _seconds_to_hhmmss(total_sec)
            raise web.HTTPBadRequest(text=f"{field_name} 必须大于 0")
        parts = stripped.split(':')
        if len(parts) == 3 and all(p and p.isascii() and p.isdigit() for p in parts):
            hours = _parse_ascii_int(parts[0], field_name, err_msg)
            minutes = _parse_ascii_int(parts[1], field_name, err_msg)
            seconds = _parse_ascii_int(parts[2], field_name, err_msg)
            if minutes < 60 and seconds < 60 and (hours * 3600 + minutes * 60 + seconds) > 0:
                return stripped
    raise web.HTTPBadRequest(text=err_msg)


def _validate_safe_filename_component(val, field_name: str = 'filename_prefix', *, allow_empty: bool = True) -> None:
    if val is None or (isinstance(val, str) and val == ''):
        if allow_empty:
            return
        raise web.HTTPBadRequest(text=f"{field_name} 不能为空")
    if not isinstance(val, str):
        raise web.HTTPBadRequest(text=f"{field_name} 必须为字符串")
    if not val.strip():
        raise web.HTTPBadRequest(text=f"{field_name} 不能为空白字符")
    if _has_control_chars(val):
        raise web.HTTPBadRequest(text=f"{field_name} 包含非法控制字符")
    if '..' in val:
        raise web.HTTPBadRequest(text=f"{field_name} 禁止包含 '..'")
    if any(ch in _FORBIDDEN_FILENAME_CHARS for ch in val):
        raise web.HTTPBadRequest(text=f"{field_name} 包含非法文件名或路径字符")


def _validate_http_url(val) -> None:
    if not isinstance(val, str) or not val.strip():
        raise web.HTTPBadRequest(text="url 不能为空")
    if _has_control_chars(val):
        raise web.HTTPBadRequest(text="url 包含非法控制字符")
    cleaned = val.strip()
    if any(ch.isspace() for ch in cleaned):
        raise web.HTTPBadRequest(text="url 不能包含空白字符")
    try:
        parsed = urlparse(cleaned)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError:
        raise web.HTTPBadRequest(text="url 必须为合法的 http:// 或 https:// 地址")
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.netloc or not hostname:
        raise web.HTTPBadRequest(text="url 必须为合法的 http:// 或 https:// 地址")


def _validate_override_fields(override) -> None:
    if override is None:
        return
    if not isinstance(override, dict):
        raise web.HTTPBadRequest(text="override 必须为 JSON 对象")
    if 'file_size' in override:
        override['file_size'] = _validate_non_negative_int(override['file_size'], 'override.file_size')
    if 'segment_time' in override:
        override['segment_time'] = _validate_segment_time(override['segment_time'], 'override.segment_time')
    if 'stream_read_timeout' in override:
        override['stream_read_timeout'] = _validate_positive_int(
            override['stream_read_timeout'], 'override.stream_read_timeout'
        )
    if 'stream_stall_timeout' in override:
        override['stream_stall_timeout'] = _validate_non_negative_number(
            override['stream_stall_timeout'], 'override.stream_stall_timeout'
        )
    if 'filename_prefix' in override:
        _validate_safe_filename_component(
            override['filename_prefix'], 'override.filename_prefix', allow_empty=True
        )
    _validate_title_translate_fields(override, prefix='override.', require_when_enabled=False)


def _validate_title_translate_fields(
    data: dict,
    *,
    prefix: str = '',
    require_when_enabled: bool = True,
) -> None:
    if 'title_translate_enabled' in data and data['title_translate_enabled'] not in (None, ''):
        raw_enabled = data['title_translate_enabled']
        if isinstance(raw_enabled, bool):
            pass
        elif isinstance(raw_enabled, str) and raw_enabled.strip().lower() in (
            'true', 'false', '1', '0', 'yes', 'no', 'on', 'off'
        ):
            data['title_translate_enabled'] = raw_enabled.strip().lower() in ('true', '1', 'yes', 'on')
        elif isinstance(raw_enabled, int) and raw_enabled in (0, 1):
            data['title_translate_enabled'] = bool(raw_enabled)
        else:
            raise web.HTTPBadRequest(text=f"{prefix}title_translate_enabled 必须为布尔值")

    if 'title_translate_api_base' in data and data['title_translate_api_base'] is not None:
        raw_base = data['title_translate_api_base']
        if not isinstance(raw_base, str):
            raise web.HTTPBadRequest(text=f"{prefix}title_translate_api_base 必须为字符串")
        if raw_base.strip():
            try:
                data['title_translate_api_base'] = normalize_api_base(raw_base, strict=True)
            except ValueError as exc:
                raise web.HTTPBadRequest(text=str(exc))
        else:
            data['title_translate_api_base'] = ''

    if 'title_translate_api_key' in data and data['title_translate_api_key'] is not None:
        raw_key = data['title_translate_api_key']
        if not isinstance(raw_key, str):
            raise web.HTTPBadRequest(text=f"{prefix}title_translate_api_key 必须为字符串")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_key):
            raise web.HTTPBadRequest(text=f"{prefix}title_translate_api_key 包含非法控制字符")
        data['title_translate_api_key'] = raw_key.strip()

    if 'title_translate_model' in data and data['title_translate_model'] is not None:
        raw_model = data['title_translate_model']
        if not isinstance(raw_model, str):
            raise web.HTTPBadRequest(text=f"{prefix}title_translate_model 必须为字符串")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_model):
            raise web.HTTPBadRequest(text=f"{prefix}title_translate_model 包含非法控制字符")
        data['title_translate_model'] = raw_model.strip()

    if 'title_translate_mode' in data and data['title_translate_mode'] not in (None, ''):
        raw_mode = data['title_translate_mode']
        if not isinstance(raw_mode, str) or raw_mode.strip().lower() not in _TITLE_TRANSLATE_VALID_MODES:
            raise web.HTTPBadRequest(
                text=f"{prefix}title_translate_mode 仅支持 on_overflow 或 always"
            )
        data['title_translate_mode'] = raw_mode.strip().lower()

    if 'title_translate_prompt' in data and data['title_translate_prompt'] is not None:
        if not isinstance(data['title_translate_prompt'], str):
            raise web.HTTPBadRequest(text=f"{prefix}title_translate_prompt 必须为字符串")

    if 'title_translate_timeout' in data and data['title_translate_timeout'] not in (None, ''):
        raw_timeout = data['title_translate_timeout']
        if isinstance(raw_timeout, bool):
            raise web.HTTPBadRequest(text=f"{prefix}title_translate_timeout 必须为数字")
        try:
            parsed_timeout = float(raw_timeout)
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text=f"{prefix}title_translate_timeout 必须为数字")
        if not math.isfinite(parsed_timeout) or not (
            _TITLE_TRANSLATE_MIN_TIMEOUT <= parsed_timeout <= _TITLE_TRANSLATE_MAX_TIMEOUT
        ):
            raise web.HTTPBadRequest(
                text=(
                    f"{prefix}title_translate_timeout 必须在 "
                    f"{int(_TITLE_TRANSLATE_MIN_TIMEOUT)}~{int(_TITLE_TRANSLATE_MAX_TIMEOUT)} 秒之间"
                )
            )
        data['title_translate_timeout'] = (
            int(parsed_timeout) if parsed_timeout.is_integer() else parsed_timeout
        )

    if require_when_enabled and parse_bool_flag(data.get('title_translate_enabled'), default=False):
        missing = []
        if not (isinstance(data.get('title_translate_api_base'), str) and data['title_translate_api_base'].strip()):
            missing.append('API Base URL（title_translate_api_base）')
        if not (isinstance(data.get('title_translate_model'), str) and data['title_translate_model'].strip()):
            missing.append('模型名称（title_translate_model）')
        if missing:
            raise web.HTTPBadRequest(
                text=f"开启 YouTube 标题翻译时，以下配置不能为空：{'、'.join(missing)}"
            )


def _redact_streamer_dict(streamer_dict: dict) -> dict:
    if not isinstance(streamer_dict, dict):
        return streamer_dict
    copied = dict(streamer_dict)
    if isinstance(copied.get('override'), dict):
        copied['override'] = redact_title_translate_api_key(copied['override'])
    return copied


_MAX_UPLOAD_PATH_LENGTH = 512
_MAX_UPLOAD_PATH_DEPTH = 32
_MAX_UPLOAD_COMPONENT_BYTES = 255
_UPLOAD_ALLOWED_MEDIA_EXTENSIONS = frozenset({
    '.mp4', '.flv', '.3gp', '.webm', '.mkv', '.ts', '.mov', '.avi', '.m4v', '.wmv',
})
_UPLOAD_ALLOWED_COVER_EXTENSIONS = frozenset({
    '.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp',
})
_INVALID_COOKIE_BILI_CODES = frozenset({-101, -111})
_UPLOAD_STREAMER_INT_FIELDS = (
    'tid',
    'tid_v2',
    'copyright',
    'dtime',
    'dolby',
    'hires',
    'charging_pay',
    'no_reprint',
    'is_only_self',
    'up_selection_reply',
    'up_close_reply',
    'up_close_danmu',
    'section_id',
)
_UPLOAD_STREAMER_STR_FIELDS = (
    'title',
    'copyright_source',
    'cover_path',
    'description',
    'dynamic',
    'uploader',
    'user_cookie',
    'extra_fields',
)
_DB_CLIENT_ERRORS = (IntegrityError, DataError, ProgrammingError, InterfaceError)


class _InvalidCookieError(ValueError):
    """Cookie 文件内容为空或已失效。"""


async def _parse_json_dict(request) -> dict:
    """安全解析 JSON 对象请求体，透传 aiohttp 内置 HTTPException（如 413）。"""
    try:
        json_data = await request.json()
    except web.HTTPException:
        raise
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
        raise web.HTTPBadRequest(text="Invalid JSON body")
    if not isinstance(json_data, dict):
        raise web.HTTPBadRequest(text="Invalid request body")
    return json_data


def _validate_positive_record_id(record_id) -> int:
    if isinstance(record_id, bool) or not isinstance(record_id, int) or record_id <= 0:
        raise web.HTTPBadRequest(text="id 必须为正整数")
    return record_id


def _validate_safe_upload_path(file_path, base_dir: Optional[str] = None) -> str:
    """校验手动上传文件路径必须落在当前工作目录内且为允许的视频媒体格式。"""
    try:
        safe_path, _ = resolve_safe_workspace_path(
            file_path,
            base_dir=base_dir,
            allowed_extensions=_UPLOAD_ALLOWED_MEDIA_EXTENSIONS,
            max_path_length=_MAX_UPLOAD_PATH_LENGTH,
            max_path_depth=_MAX_UPLOAD_PATH_DEPTH,
            max_component_bytes=_MAX_UPLOAD_COMPONENT_BYTES,
            label="上传文件",
            allowed_ext_hint="上传文件仅支持常见视频媒体格式",
        )
    except DumpPathError as exc:
        if exc.status_code == 403:
            raise web.HTTPForbidden(text=str(exc))
        raise web.HTTPBadRequest(text=str(exc))
    return safe_path


def _is_registered_cover_path(cover_path: str) -> bool:
    with SessionLocal() as db:
        found = db.scalars(
            select(UploadStreamers.id)
            .where(UploadStreamers.cover_path == cover_path)
            .limit(1)
        ).first()
        return found is not None


def _validate_safe_cover_path(cover_path, base_dir: Optional[str] = None) -> Optional[str]:
    """校验手动上传时的封面路径：限制图片格式、禁止路径穿越/敏感目录，工作目录外绝对路径仅允许已登记模板路径。"""
    if cover_path is None or cover_path == '':
        return cover_path
    if not isinstance(cover_path, str):
        raise web.HTTPBadRequest(text="cover_path 必须为字符串")
    if not cover_path.strip() or cover_path != cover_path.strip():
        raise web.HTTPBadRequest(text="cover_path 不能为空或包含首尾空白")
    if _has_control_chars(cover_path):
        raise web.HTTPBadRequest(text="cover_path 包含非法控制字符")
    try:
        encoded = cover_path.encode('utf-8')
    except UnicodeEncodeError:
        raise web.HTTPBadRequest(text="cover_path 包含非法 Unicode 字符")
    if len(cover_path) > _MAX_UPLOAD_PATH_LENGTH or len(encoded) > _MAX_UPLOAD_PATH_LENGTH:
        raise web.HTTPBadRequest(text="cover_path 路径长度超出限制")
    if cover_path.endswith(('/', '\\')):
        raise web.HTTPBadRequest(text="cover_path 不能以路径分隔符结尾")
    if re.match(r'^[a-zA-Z]:(?![/\\])', cover_path):
        raise web.HTTPForbidden(text="cover_path 禁止使用带盘符的相对路径")
    norm = cover_path.replace('\\', '/')
    if norm.startswith('//'):
        raise web.HTTPForbidden(text="cover_path 禁止使用 UNC 路径")
    parts = [part for part in norm.split('/') if part]
    if not parts or '..' in parts:
        raise web.HTTPForbidden(text="cover_path 禁止路径穿越（..）")
    basename = parts[-1]
    _, ext = os.path.splitext(basename)
    if basename in {'.', '..'} or ext.lower() not in _UPLOAD_ALLOWED_COVER_EXTENSIONS or len(basename) <= len(ext):
        raise web.HTTPBadRequest(text="cover_path 仅支持常见图片格式")
    if _is_sensitive_cookie_path(norm):
        raise web.HTTPForbidden(text="cover_path 禁止指向敏感系统目录")

    is_absolute = (
        os.path.isabs(cover_path)
        or norm.startswith('/')
        or bool(re.match(r'^[a-zA-Z]:[/\\]', cover_path))
    )
    if not is_absolute:
        try:
            resolve_safe_workspace_path(
                cover_path,
                base_dir=base_dir,
                allowed_extensions=_UPLOAD_ALLOWED_COVER_EXTENSIONS,
                max_path_length=_MAX_UPLOAD_PATH_LENGTH,
                max_path_depth=_MAX_UPLOAD_PATH_DEPTH,
                max_component_bytes=_MAX_UPLOAD_COMPONENT_BYTES,
                label="封面文件",
                allowed_ext_hint="cover_path 仅支持常见图片格式",
            )
        except DumpPathError as exc:
            if exc.status_code == 403:
                raise web.HTTPForbidden(text=str(exc))
            raise web.HTTPBadRequest(text=str(exc))
        return cover_path

    if _has_symlink_component(cover_path):
        resolved = os.path.realpath(cover_path).replace('\\', '/')
        resolved_clean = resolved[4:] if resolved.startswith('//?/') else resolved
        resolved_basename = resolved_clean.rsplit('/', 1)[-1]
        _, resolved_ext = os.path.splitext(resolved_basename)
        if (
            resolved_ext.lower() not in _UPLOAD_ALLOWED_COVER_EXTENSIONS
            or len(resolved_basename) <= len(resolved_ext)
            or _is_sensitive_cookie_path(resolved_clean)
        ):
            raise web.HTTPForbidden(text="cover_path 符号链接目标不合法")

    if not _is_registered_cover_path(cover_path):
        raise web.HTTPForbidden(text="cover_path 为工作目录外绝对路径且未在投稿模板中登记")
    return cover_path


def _validate_upload_streamer_payload(data: dict, *, is_update: bool = False) -> None:
    """校验投稿模板的必填、非空与全部可持久化字段类型，防止数据库约束/类型异常泄漏为 500。"""
    if not is_update or 'template_name' in data:
        template_name = data.get('template_name')
        if not isinstance(template_name, str) or not template_name.strip():
            raise web.HTTPBadRequest(text="template_name 必须为非空字符串")
    if not is_update or 'tags' in data:
        tags = data.get('tags')
        if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            raise web.HTTPBadRequest(text="tags 必须为字符串列表")
    for field in _UPLOAD_STREAMER_INT_FIELDS:
        if field in data and data[field] is not None:
            val = data[field]
            if isinstance(val, bool) or not isinstance(val, int):
                raise web.HTTPBadRequest(text=f"{field} 必须为整数")
            if field == 'tid' and not (0 <= val <= 65535):
                raise web.HTTPBadRequest(text="tid 必须在 0 到 65535 之间")
            if field == 'tid_v2' and not (0 <= val <= 4294967295):
                raise web.HTTPBadRequest(text="tid_v2 必须在 0 到 4294967295 之间")
    for field in _UPLOAD_STREAMER_STR_FIELDS:
        if field in data and data[field] is not None:
            if not isinstance(data[field], str):
                raise web.HTTPBadRequest(text=f"{field} 必须为字符串")
    if 'credits' in data and data['credits'] is not None:
        if not isinstance(data['credits'], list):
            raise web.HTTPBadRequest(text="credits 必须为列表")


def _is_bili_cookie_error(exc: BaseException) -> bool:
    """判断 B 站上游异常是否由 Cookie 失效/未登录引起。"""
    if isinstance(exc, _InvalidCookieError):
        return True
    if exc.args and isinstance(exc.args[0], dict):
        payload = exc.args[0]
        code = payload.get('code')
        if isinstance(code, int) and code in _INVALID_COOKIE_BILI_CODES:
            return True
        if isinstance(code, int) and code != 0:
            msg = str(payload.get('message') or payload.get('msg') or '').lower()
            if any(kw in msg for kw in ('未登录', 'not login', 'csrf', 'cookie')):
                return True
    return False


def _validate_configuration_payload(data: dict) -> None:
    if 'file_size' in data:
        data['file_size'] = _validate_non_negative_int(data['file_size'], 'file_size')
    if 'segment_time' in data:
        data['segment_time'] = _validate_segment_time(data['segment_time'], 'segment_time')
    for key in ('pool1_size', 'pool2_size'):
        if key in data:
            data[key] = _validate_positive_int(data[key], key)
    if 'stream_read_timeout' in data:
        data['stream_read_timeout'] = _validate_positive_int(
            data['stream_read_timeout'], 'stream_read_timeout'
        )
    for key in (
        'event_loop_interval',
        'delay',
        'disk_stop_threshold_gb',
        'disk_upload_threshold_gb',
        'stream_stall_timeout',
    ):
        if key in data:
            data[key] = _validate_non_negative_number(data[key], key)
    if 'filename_prefix' in data:
        _validate_safe_filename_component(data['filename_prefix'], 'filename_prefix', allow_empty=True)
    if 'auto_repair_flv' in data and data['auto_repair_flv'] is not None:
        raw_repair = data['auto_repair_flv']
        if isinstance(raw_repair, bool):
            pass
        elif isinstance(raw_repair, str) and raw_repair.strip().lower() in (
            'true', 'false', '1', '0', 'yes', 'no', 'on', 'off'
        ):
            data['auto_repair_flv'] = raw_repair.strip().lower() in ('true', '1', 'yes', 'on')
        elif isinstance(raw_repair, int) and raw_repair in (0, 1):
            data['auto_repair_flv'] = bool(raw_repair)
        else:
            raise web.HTTPBadRequest(text="auto_repair_flv 必须为布尔值")
    if 'notify_smtp_port' in data and data['notify_smtp_port'] not in (None, ''):
        parsed_smtp, _, port_error = parse_smtp_config(data, strict_port=True)
        if port_error:
            raise web.HTTPBadRequest(text=port_error)
        data['notify_smtp_port'] = parsed_smtp['port']
    if is_notify_enabled_value(data.get('notify_email_enabled')):
        _, missing, port_error = parse_smtp_config(data, strict_port=True)
        if port_error:
            raise web.HTTPBadRequest(text=port_error)
        if missing:
            raise web.HTTPBadRequest(
                text=f"开启邮件告警时，以下 SMTP 配置不能为空：{'、'.join(missing)}"
            )
    _validate_title_translate_fields(data, require_when_enabled=True)


def _validate_streamer_payload(data: dict, *, legacy_remark: Optional[str] = None) -> None:
    remark = data.get('remark')
    if not isinstance(remark, str) or not remark.strip():
        raise web.HTTPBadRequest(text="备注不能为空")
    if legacy_remark is None or remark != legacy_remark:
        _validate_safe_filename_component(remark, field_name='remark', allow_empty=False)
    _validate_http_url(data.get('url'))
    if 'filename_prefix' in data:
        _validate_safe_filename_component(
            data['filename_prefix'], field_name='filename_prefix', allow_empty=True
        )
    if 'override' in data:
        _validate_override_fields(data['override'])


def _validate_cookie_file_path(value) -> bool:
    """校验用户提交的 Cookie 文件路径，防止目录穿越、软链接逃逸与敏感系统路径注入"""
    if not isinstance(value, str) or not value.strip():
        return False
    if value != value.strip():
        return False
    if any(ord(ch) < 32 for ch in value):
        return False
    if re.match(r'^[a-zA-Z]:(?![/\\])', value):
        return False
    norm = value.replace('\\', '/')
    if norm.startswith('//'):
        return False
    if '..' in [part for part in norm.split('/') if part]:
        return False
    basename = norm.rsplit('/', 1)[-1]
    if not basename.lower().endswith('.json') or len(basename) <= 5:
        return False
    if _is_sensitive_cookie_path(norm):
        return False
    if _has_symlink_component(value):
        resolved = os.path.realpath(value).replace('\\', '/')
        resolved_clean = resolved[4:] if resolved.startswith('//?/') else resolved
        resolved_basename = resolved_clean.rsplit('/', 1)[-1]
        if not resolved_basename.lower().endswith('.json') or len(resolved_basename) <= 5:
            return False
        if _is_sensitive_cookie_path(resolved_clean):
            return False
    return True


def _is_registered_cookie_file(file_path: str) -> bool:
    """校验传入的 Cookie 文件路径是否已登记在 bilibili-cookies 或现有投稿模板中"""
    if not file_path:
        return False
    if not _validate_cookie_file_path(file_path):
        return False
    with SessionLocal() as db:
        registered = db.scalars(
            select(Configuration.value).where(Configuration.key == 'bilibili-cookies')
        ).all()
        if file_path in registered:
            return True
        template_cookies = db.scalars(
            select(UploadStreamers.user_cookie).where(
                UploadStreamers.user_cookie.is_not(None),
                UploadStreamers.user_cookie != ''
            )
        ).all()
    return file_path in template_cookies


def set_global_password(password: str):
    """
    设置全局密码
    :param password: 要设置的密码
    """
    global GLOBAL_PASSWORD
    GLOBAL_PASSWORD = password


def check_url_auth(auth_header: str) -> bool:
    """
    验证URL参数中的认证信息
    :param auth_header: 包含认证信息的Authorization头
    :return: 认证是否成功
    """
    # 使用全局密码变量
    if not GLOBAL_PASSWORD:
        return True  # 如果没有设置密码，则允许访问
    
    # 使用现有的 check_access 函数验证认证信息
    auth_dict = {'biliup': GLOBAL_PASSWORD}
    return check_access(auth_dict, auth_header)

@routes.get('/api/basic')
async def get_basic_config(request):
    res = {
        "line": config.data.get('lines', 'AUTO'),
        "limit": config.data.get('threads', 3),
    }
    if config.data.get("toml"):
        res['toml'] = True
    else:
        res['user'] = {
            "SESSDATA": config.data.get('user', {}).get('cookies', {}).get('SESSDATA', ''),
            "bili_jct": config.data.get('user', {}).get('cookies', {}).get('bili_jct', ''),
            "DedeUserID__ckMd5": config.data.get('user', {}).get('cookies', {}).get('DedeUserID__ckMd5', ''),
            "DedeUserID": config.data.get('user', {}).get('cookies', {}).get('DedeUserID', ''),
            "access_token": config.data.get('user', {}).get('access_token', ''),
        }

    return web.json_response(res)

@routes.get('/url-status')
async def url_status(request):
    from biliup.app import context
    plugin_info = context.get('PluginInfo')
    return web.json_response(plugin_info.url_status if plugin_info is not None else {})

@routes.post('/api/setbasic')
async def set_basic_config(request):
    post_data = await request.json()
    config.data['lines'] = post_data.get('line', 'AUTO')
    if config.data['lines'] == 'cos':
        config.data['lines'] = 'cos-internal'
    config.data['threads'] = post_data.get('limit', 3)
    if not config.data.get("toml"):
        cookies = {
            "SESSDATA": str(post_data.get('user', {}).get('SESSDATA', '')),
            "bili_jct": str(post_data.get('user', {}).get('bili_jct', '')),
            "DedeUserID__ckMd5": str(post_data.get('user', {}).get('DedeUserID__ckMd5', '')),
            "DedeUserID": str(post_data.get('user', {}).get('DedeUserID', '')),
        }
        config.data['user'] = config.data.get('user', {})
        config.data['user']['cookies'] = cookies
        config.data['user']['access_token'] = str(post_data.get('user', {}).get('access_token', ''))
    return web.json_response({"status": 200})

@routes.get('/api/getconfig')
async def get_streamer_config(request):
    return web.json_response(config.data.get('streamers', {}))

@routes.get('/api/save')
async def save_config(request):
    config.save()
    biliup.common.reload.global_reloader.triggered = True
    import logging
    logger = logging.getLogger('biliup')
    logger.info("配置保存，将在进程空闲时重启")
    return web.json_response({"status": 200}, status=200)

@routes.get('/')
async def root_handler(request):
    raise web.HTTPFound('/index.html')

@routes.get('/api/login_by_cookie')
async def cookie_login(request):
    if config.data.get("toml"):
        logger.debug("trying to login by cookie")
        try:
            await asyncio.to_thread(stream_gears.login_by_cookies, 'cookies.json', None)
        except Exception:
            logger.exception("cookie_login failed (toml)")
            raise web.HTTPBadRequest(text="login failed")
    else:
        cookie = (config.data.get('user') or {}).get('cookies') or {}
        if not cookie:
            raise web.HTTPBadRequest(text="login failed: missing cookies")
        try:
            def _do_login():
                with _bili_client() as bili:
                    bili.login_by_cookies(cookie)

            await asyncio.to_thread(_do_login)
        except Exception:
            logger.exception("cookie_login failed")
            raise web.HTTPBadRequest(text="login failed")
    return web.json_response({"status": 200})


# async def sms_login(request):
#     pass


# async def sms_send(request):
#     # post_data = await request.json()

#     pass


def check_similar_remark(json_data, exclude_remark=None):
    '''
    :return: similar remark or None
    '''
    remark = json_data.get('remark')
    if not remark:
        return None
    _cache = copy.deepcopy(config.get('streamers', {}))
    for fname, data in _cache.items():
        if exclude_remark is not None and fname == exclude_remark:
            continue
        if (
            remark in fname
            or
            fname in remark
        ) and (
            json_data.get('url') != data.get('url')
        ):
            return fname
    return None


@routes.get('/v1/get_qrcode')
async def qrcode_get(request):
    try:
        raw = await asyncio.to_thread(stream_gears.get_qrcode, None)
        r = json.loads(raw)
    except Exception:
        logger.exception("get qrcode error")
        raise web.HTTPBadRequest(text="get qrcode failed")
    return web.json_response(r)


from biliup.common.qr_worker import qr_login_worker

_qr_pool = None
_qr_pool_lock = threading.Lock()
_active_qr_procs = set()
_qr_login_worker = qr_login_worker


def _terminate_qr_process(proc):
    if proc is None:
        return
    try:
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=3)
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=1)
                if proc.is_alive():
                    logger.warning("QR login subprocess (pid=%s) still alive after kill()", getattr(proc, "pid", None))
        else:
            proc.join(timeout=1)
    except Exception:
        pass


def _get_qr_pool():
    global _qr_pool
    with _qr_pool_lock:
        if _qr_pool is None:
            mp_ctx = multiprocessing.get_context('spawn')
            _qr_pool = concurrent.futures.ProcessPoolExecutor(max_workers=2, mp_context=mp_ctx)
        return _qr_pool


def _shutdown_qr_pool():
    global _qr_pool
    with _qr_pool_lock:
        pool_ref = _qr_pool
        _qr_pool = None
        active_procs = list(_active_qr_procs)
        _active_qr_procs.clear()
    for proc in active_procs:
        _terminate_qr_process(proc)
    if pool_ref is not None:
        processes = list((getattr(pool_ref, '_processes', None) or {}).values())
        pool_ref.shutdown(wait=False, cancel_futures=True)
        for proc in processes:
            try:
                if proc.is_alive():
                    proc.terminate()
            except Exception:
                pass
        for proc in processes:
            try:
                proc.join(timeout=3)
                if proc.is_alive():
                    proc.kill()
                    proc.join(timeout=1)
            except Exception:
                pass


atexit.register(_shutdown_qr_pool)


async def _run_qrcode_login(payload_json: str, timeout: float = 180.0, request=None) -> str:
    """在可取消的独立子进程中执行扫码轮询，客户端断开或超时时立即终止子进程，避免阻塞后续扫码。"""
    mp_ctx = multiprocessing.get_context('spawn')
    parent_conn, child_conn = mp_ctx.Pipe(duplex=False)
    proc = mp_ctx.Process(target=qr_login_worker, args=(payload_json, child_conn), daemon=True)
    with _qr_pool_lock:
        _active_qr_procs.add(proc)
    try:
        proc.start()
        try:
            child_conn.close()
        except Exception:
            pass
        deadline = time.monotonic() + timeout
        while True:
            if request is not None:
                transport = getattr(request, 'transport', None)
                if transport is None or transport.is_closing():
                    raise asyncio.CancelledError("client disconnected during qrcode login")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError("qrcode login timed out")
            ready = await asyncio.to_thread(parent_conn.poll, min(0.25, remaining))
            if ready:
                status, payload = parent_conn.recv()
                if status == 'ok':
                    return payload
                raise RuntimeError(payload)
            if not proc.is_alive():
                if parent_conn.poll(0):
                    status, payload = parent_conn.recv()
                    if status == 'ok':
                        return payload
                    raise RuntimeError(payload)
                raise RuntimeError(f"qrcode login process exited unexpectedly (code={proc.exitcode})")
    finally:
        try:
            parent_conn.close()
        except Exception:
            pass
        with _qr_pool_lock:
            _active_qr_procs.discard(proc)
        await asyncio.to_thread(_terminate_qr_process, proc)


@routes.post('/v1/login_by_qrcode')
async def qrcode_login(request):
    post_data = await request.json()
    try:
        res = await _run_qrcode_login(json.dumps(post_data), timeout=180.0, request=request)
        data = json.loads(res)
        mid = str(data["token_info"]["mid"])
        if not mid.isdigit():
            raise ValueError("invalid mid")
        os.makedirs('data', exist_ok=True)
        filename = f'data/{mid}.json'
        fd, tmp_path = tempfile.mkstemp(prefix=f'.{mid}.json.', suffix='.tmp', dir='data')
        try:
            if os.name != 'nt':
                os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as file:
                fd = None
                file.write(res)
                file.flush()
                os.fsync(file.fileno())
            os.replace(tmp_path, filename)
            tmp_path = None
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp_path is not None:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
        return web.json_response({
            'filename': filename
        })
    except asyncio.CancelledError:
        logger.info('login_by_qrcode cancelled (client disconnected)')
        raise
    except Exception:
        logger.exception('login_by_qrcode')
        raise web.HTTPBadRequest(text="login failed")

@routes.get('/api/check_tag')
async def tag_check(request):
    tag = request.rel_url.query.get('tag', '').strip()
    if not tag:
        raise web.HTTPBadRequest(text="缺少 tag 参数")

    def _do_check_tag():
        with _bili_client() as bili:
            return bili.check_tag(tag)

    try:
        passed = await asyncio.to_thread(_do_check_tag)
    except requests.Timeout:
        logger.warning('check_tag timeout for tag=%s', tag)
        raise web.HTTPGatewayTimeout(text="tag check timeout")
    except Exception as e:
        logger.warning('check_tag error for tag=%s: %s', tag, e)
        raise web.HTTPBadGateway(text="tag check failed")
    if passed:
        return web.json_response({"status": 200})
    raise web.HTTPBadRequest(text="标签违禁")


@routes.get('/v1/videos')
async def streamers(request):
    media_extensions = {'.mp4', '.flv', '.3gp', '.webm', '.mkv', '.ts'}
    _blacklist = {'next-env.d.ts'}
    # 获取文件列表
    file_list = []
    i = 1
    for file_name in os.listdir('.'):
        if file_name in _blacklist:
            continue
        name, ext = os.path.splitext(file_name)
        if ext.lower() in media_extensions:
            try:
                st = os.stat(file_name)
            except OSError:
                continue
            file_list.append({'key': i, 'name': file_name, 'updateTime': st.st_mtime,
                              'size': st.st_size})
            i += 1
    return web.json_response(file_list)


@routes.get('/v1/streamer-info')
async def streamers(request):
    res = []
    with SessionLocal() as db:
        result = db.scalars(select(StreamerInfo))
        for s_info in result:
            streamer_info = s_info.as_dict()
            streamer_info['files'] = []
            for file in s_info.filelist:
                tmp = file.as_dict()
                del tmp['streamer_info_id']
                streamer_info['files'].append(tmp)
            streamer_info['date'] = int(streamer_info['date'].timestamp())
            res.append(streamer_info)
    return web.json_response(res)


@routes.get('/v1/streamers')
async def streamers(request):
    from biliup.app import context
    from biliup.common.util import check_timerange
    res = []
    with SessionLocal() as db:
        result = db.scalars(select(LiveStreamers))
        for ls in result:
            temp = ls.as_dict()
            url = temp['url']
            status = 'Idle'
            if context['PluginInfo'].url_status.get(url) == 1:
                status = 'Working'
            if not check_timerange(temp['remark']):
                status = 'OutOfSchedule'
            if context['url_upload_count'].get(url, 0) > 0:
                status = 'Inspecting'
            temp['status'] = status
            if temp.get("upload_streamers_id"):  # 返回 upload_id 而不是 upload_streamers
                temp["upload_id"] = temp["upload_streamers_id"]
            temp.pop("upload_streamers_id")
            res.append(_redact_streamer_dict(temp))
    return web.json_response(res)


@routes.post('/v1/streamers')
async def add_lives(request):
    from biliup.app import context
    try:
        json_data = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text="Invalid JSON body")
    if not isinstance(json_data, dict):
        raise web.HTTPBadRequest(text="Invalid request body")
    _validate_streamer_payload(json_data)
    similar_remark = check_similar_remark(json_data)
    if similar_remark:
        raise web.HTTPBadRequest(text=f"{json_data['remark']} 与现存备注 {similar_remark} 存在部分重复，禁止添加")
    uid = json_data.get('upload_id')
    with SessionLocal() as db:
        if uid:
            us = db.get(UploadStreamers, uid)
            if us is None:
                raise web.HTTPBadRequest(text=f"Upload streamer {uid} not found")
            to_save = LiveStreamers(**LiveStreamers.filter_parameters(json_data), upload_streamers_id=us.id)
        else:
            to_save = LiveStreamers(**LiveStreamers.filter_parameters(json_data))
        try:
            db.add(to_save)
            db.commit()
        # db.flush(to_save)
        except Exception as e:
            logger.exception("Error handling request")
            raise web.HTTPBadRequest(text=str(e))
        config.load_from_db(db)
        context['PluginInfo'].add(json_data['remark'], json_data['url'])
        return web.json_response(_redact_streamer_dict(to_save.as_dict()))


_STREAM_AFFECTING_OVERRIDE_KEYS = frozenset({
    'downloader',
    'mesio_path',
    'format',
    'segment_time',
    'file_size',
    'opt_args',
    'time_range',
    'stream_read_timeout',
    'stream_stall_timeout',
    'proxy',
    'user',
    'bili_cookie',
    'bili_cookie_file',
    'bili_qn',
    'bili_protocol',
    'bili_cdn',
    'bili_cdn_fallback',
    'bili_liveapi',
    'bili_fallback_api',
    'bili_api_list',
    'bili_anonymous_origin',
    'bili_wait_transcode',
    'bili_wait_transcode_timeout',
    'bili_transcode_fallback_ffmpeg',
    'bili_hls_transcode_timeout',
    'bili_hls_timeout',
    'bili_ov2cn',
    'bili_force_source',
    'bili_normalize_cn204',
    'bili_replace_cn01',
    'bili_transcode_recheck_segment_time',
    'bili_transcode_recheck_max_segments',
    'douyu_rate',
    'douyu_cdn',
    'douyu_disable_interactive_game',
    'douyin_quality',
    'douyin_protocol',
    'douyin_double_screen',
    'douyin_true_origin',
    'huya_max_ratio',
    'huya_cdn',
    'huya_cdn_fallback',
    'huya_protocol',
    'huya_imgplus',
    'huya_mobile_api',
    'huya_use_wup',
    'cc_protocol',
    'twitch_disable_ads',
    'youtube_prefer_vcodec',
    'youtube_prefer_acodec',
    'youtube_max_resolution',
    'youtube_max_videosize',
    'youtube_before_date',
    'youtube_after_date',
    'youtube_enable_download_live',
    'youtube_enable_download_playback',
})


def _normalize_override_value(val):
    if val == '' or val == [] or val == {}:
        return None
    return val


_OVERRIDE_COMPARE_NORMALIZERS = (
    ('file_size', _validate_non_negative_int),
    ('segment_time', _validate_segment_time),
    ('stream_read_timeout', _validate_positive_int),
    ('stream_stall_timeout', _validate_non_negative_number),
)


def _normalize_override_for_compare(override) -> dict:
    if not isinstance(override, dict):
        return {}
    normalized = dict(override)
    for key, validator in _OVERRIDE_COMPARE_NORMALIZERS:
        if key in normalized:
            try:
                normalized[key] = validator(normalized[key], f'override.{key}')
            except (web.HTTPException, ValueError, OverflowError):
                pass
    return normalized


def _should_stop_active_download_on_update(old_snapshot: dict, new_data: dict) -> bool:
    if old_snapshot.get('url') != new_data.get('url'):
        return True
    if (old_snapshot.get('format') or None) != (new_data.get('format') or None):
        return True
    if (old_snapshot.get('opt_args') or None) != (new_data.get('opt_args') or None):
        return True
    if (old_snapshot.get('time_range') or None) != (new_data.get('time_range') or None):
        return True
    old_ov = _normalize_override_for_compare(old_snapshot.get('override'))
    new_ov = _normalize_override_for_compare(new_data.get('override'))
    for key in _STREAM_AFFECTING_OVERRIDE_KEYS:
        if _normalize_override_value(old_ov.get(key)) != _normalize_override_value(new_ov.get(key)):
            return True
    return False


@routes.put('/v1/streamers')
async def lives(request):
    from biliup.app import context
    from biliup.downloader import invalidate_download_url, stop_active_download
    try:
        json_data = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text="Invalid JSON body")
    if not isinstance(json_data, dict) or json_data.get('id') is None:
        raise web.HTTPBadRequest(text="Invalid request body")
    streamer_id = json_data['id']
    with SessionLocal() as db:
        old = db.get(LiveStreamers, streamer_id)
        if old is None:
            raise web.HTTPNotFound(text="Streamer not found")
        if isinstance(json_data.get('override'), dict) and isinstance(old.override, dict):
            restore_masked_api_key(json_data['override'], old.override)
        _validate_streamer_payload(json_data, legacy_remark=old.remark)
        old_url = old.url
        old_snapshot = {
            'url': old.url,
            'format': old.format,
            'opt_args': copy.deepcopy(old.opt_args),
            'time_range': old.time_range,
            'override': copy.deepcopy(old.override),
        }
        # 如果备注修改，才需要检查是否与现存备注存在部分重复（排除当前记录自身）
        if json_data['remark'] != old.remark:
            similar_remark = check_similar_remark(json_data, exclude_remark=old.remark)
            if similar_remark:
                raise web.HTTPBadRequest(text=f"{json_data['remark']} 与现存备注 {similar_remark} 存在部分重复，禁止修改")
        uid = json_data.get('upload_id')
        # semi-ui 不能直接为 ArrayField 设置空默认值
        # 当前端更新后，应移除这里的数据修改
        new_data = {key: json_data.get(key, None) for key in old.as_dict() if key != 'upload_streamers_id'}
        should_stop = _should_stop_active_download_on_update(old_snapshot, new_data)
        try:
            if uid:
                us = db.get(UploadStreamers, uid)
                if us is None:
                    raise web.HTTPBadRequest(text=f"Upload streamer {uid} not found")
                db.execute(update(LiveStreamers), [{**new_data, "upload_streamers_id": us.id}])
                db.commit()
            else:
                db.execute(update(LiveStreamers), [{**new_data, "upload_streamers_id": None}])
                db.commit()
        except web.HTTPException:
            raise
        except Exception as e:
            raise web.HTTPBadRequest(text=str(e))
        config.load_from_db(db)
        result_dict = db.get(LiveStreamers, streamer_id).as_dict()
    expected_url = json_data['url']
    expected_remark = json_data['remark']
    plugin_info = context.get('PluginInfo')
    if plugin_info is not None:
        plugin_info.delete(old_url)
    if should_stop:
        invalidate_download_url(old_url)
        await asyncio.to_thread(stop_active_download, old_url)
    if plugin_info is not None:
        if should_stop:
            with SessionLocal() as db:
                current = db.get(LiveStreamers, streamer_id)
                if current is not None and current.url == expected_url:
                    plugin_info.add(current.remark, current.url)
        else:
            plugin_info.add(expected_remark, expected_url)
    return web.json_response(_redact_streamer_dict(result_dict))


@routes.delete('/v1/streamers/{id}')
async def streamers(request):
    from biliup.app import context
    from biliup.downloader import invalidate_download_url, stop_active_download
    with SessionLocal() as db:
        org = db.get(LiveStreamers, request.match_info['id'])
        if org is None:
            raise web.HTTPNotFound(text="Streamer not found")
        org_url = org.url
        db.delete(org)
        db.commit()
        invalidate_download_url(org_url)
        try:
            config.load_from_db(db)
        finally:
            plugin_info = context.get('PluginInfo')
            if plugin_info is not None:
                plugin_info.delete(org_url)
    await asyncio.to_thread(stop_active_download, org_url)
    return web.Response(status=200)


@routes.get('/v1/upload/streamers')
async def get_streamers(request):
    with SessionLocal() as db:
        res = db.scalars(select(UploadStreamers))
        return web.json_response([resp.as_dict() for resp in res])


@routes.get('/v1/upload/streamers/{id}')
async def streamers_id(request):
    _id = request.match_info['id']
    with SessionLocal() as db:
        us = db.get(UploadStreamers, _id)
        if us is None:
            raise web.HTTPNotFound(text="Upload streamer not found")
        res = us.as_dict()
        return web.json_response(res)


@routes.delete('/v1/upload/streamers/{id}')
async def streamers(request):
    with SessionLocal() as db:
        us = db.get(UploadStreamers, request.match_info['id'])
        if us is None:
            raise web.HTTPNotFound(text="Upload streamer not found")
        db.delete(us)
        db.commit()
        config.load_from_db(db)
    return web.Response(status=200)


@routes.post('/v1/upload/streamers')
async def streamers_post(request):
    json_data = await _parse_json_dict(request)
    record_id = json_data.get("id")
    if record_id is not None:
        record_id = _validate_positive_record_id(record_id)
    with SessionLocal() as db:
        if record_id is not None:  # 前端未区分更新和新建, 暂时从后端区分
            existing = db.get(UploadStreamers, record_id)
            if existing is None:
                raise web.HTTPNotFound(text="Upload streamer not found")
            _validate_upload_streamer_payload(json_data, is_update=True)
            filtered = UploadStreamers.filter_parameters(json_data)
            try:
                db.execute(update(UploadStreamers), [filtered])
                db.commit()
            except _DB_CLIENT_ERRORS as exc:
                db.rollback()
                raise web.HTTPBadRequest(text=f"无效的投稿模板参数: {getattr(exc, 'orig', None) or exc}")
            id = record_id
        else:
            _validate_upload_streamer_payload(json_data, is_update=False)
            filtered = UploadStreamers.filter_parameters(json_data)
            filtered.pop("id", None)
            to_save = UploadStreamers(**filtered)
            try:
                db.add(to_save)
                db.commit()
            except _DB_CLIENT_ERRORS as exc:
                db.rollback()
                raise web.HTTPBadRequest(text=f"无效的投稿模板参数: {getattr(exc, 'orig', None) or exc}")
            id = to_save.id
        config.load_from_db(db)
        return web.json_response(db.get(UploadStreamers, id).as_dict())


@routes.put('/v1/upload/streamers')
async def streamers_put(request):
    json_data = await _parse_json_dict(request)
    record_id = json_data.get("id")
    if record_id is None:
        raise web.HTTPBadRequest(text="Missing id")
    record_id = _validate_positive_record_id(record_id)
    with SessionLocal() as db:
        existing = db.get(UploadStreamers, record_id)
        if existing is None:
            raise web.HTTPNotFound(text="Upload streamer not found")
        _validate_upload_streamer_payload(json_data, is_update=True)
        filtered = UploadStreamers.filter_parameters(json_data)
        try:
            db.execute(update(UploadStreamers), [filtered])
            db.commit()
        except _DB_CLIENT_ERRORS as exc:
            db.rollback()
            raise web.HTTPBadRequest(text=f"无效的投稿模板参数: {getattr(exc, 'orig', None) or exc}")
        config.load_from_db(db)
        return web.json_response(db.get(UploadStreamers, record_id).as_dict())


@routes.get('/v1/users')
async def users(request):
    # records = Configuration.select().where(Configuration.key == 'bilibili-cookies')
    res = []
    with SessionLocal() as db:
        records = db.scalars(
            select(Configuration).where(Configuration.key == 'bilibili-cookies'))

        for record in records:
            res.append({
                'id': record.id,
                'name': record.value,
                'value': record.value,
                'platform': record.key,
            })
    return web.json_response(res)


@routes.post('/v1/users')
async def users(request):
    try:
        json_data = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text="Invalid JSON body")
    if not isinstance(json_data, dict):
        raise web.HTTPBadRequest(text="Invalid request body")
    platform = json_data.get('platform')
    if platform != 'bilibili-cookies':
        raise web.HTTPBadRequest(text="Invalid platform")
    value = json_data.get('value')
    if not _validate_cookie_file_path(value):
        raise web.HTTPBadRequest(text="Invalid cookie file path")
    to_save = Configuration(key=platform, value=value)
    with SessionLocal() as db:
        db.add(to_save)
        db.flush()
        resp = {
            'id': to_save.id,
            'name': to_save.value,
            'value': to_save.value,
            'platform': to_save.key,
        }
        db.commit()
        return web.json_response([resp])


@routes.delete('/v1/users/{id}')
async def users(request):
    # Configuration.delete_by_id(request.match_info['id'])
    with SessionLocal() as db:
        configuration = db.get(Configuration, request.match_info['id'])
        if configuration is None or configuration.key != 'bilibili-cookies':
            raise web.HTTPNotFound(text="User not found")
        db.delete(configuration)
        db.commit()
    return web.Response(status=200)


@routes.get('/v1/configuration')
async def users(request):
    try:
        # record = Configuration.get(Configuration.key == 'config')
        with SessionLocal() as db:
            record = db.execute(
                select(Configuration).where(Configuration.key == 'config')
            ).scalar_one()
            return web.json_response(redact_title_translate_api_key(json.loads(record.value)))
    except NoResultFound:
        return web.json_response({})
    except MultipleResultsFound as e:
        return web.json_response({"status": 500, 'error': f"有多个空间配置同时存在: {e}"}, status=500)


@routes.put('/v1/configuration')
async def users(request):
    global _pot_reconcile_rev
    try:
        json_data = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text="Invalid JSON body")
    if not isinstance(json_data, dict):
        raise web.HTTPBadRequest(text="Invalid request body")
    _validate_configuration_payload(json_data)
    with SessionLocal() as db:
        try:
            record = db.execute(
                select(Configuration).where(Configuration.key == 'config')
            ).scalar_one()  # 判断是否只有一行空间配置
            try:
                existing_cfg = json.loads(record.value)
            except Exception:
                existing_cfg = None
            restore_masked_api_key(json_data, existing_cfg)
            record.value = json.dumps(json_data)
            resp = record.as_dict()
        except NoResultFound:  # 如果数据库中没有空间配置行，新建
            to_save = Configuration(key='config', value=json.dumps(json_data))
            db.add(to_save)
            db.commit()
            resp = to_save.as_dict()
        except MultipleResultsFound as e:  # 如果有多行，报错
            return web.json_response({"status": 500, 'error': f"有多个空间配置同时存在: {e}"}, status=500)
        db.commit()
        config.load_from_db(db)
    resp = dict(resp)
    resp['value'] = json.dumps(redact_title_translate_api_key(json_data))
    yt_tools = sys.modules.get('biliup.common.youtube_tools')
    if yt_tools is not None and hasattr(yt_tools, 'reconcile_pot_provider_on_config_change'):
        _pot_reconcile_rev += 1
        rev = _pot_reconcile_rev
        try:
            await asyncio.to_thread(yt_tools.reconcile_pot_provider_on_config_change, config.data, rev=rev)
        except Exception:
            logger.warning('保存配置后对账 YouTube PO Token 托管服务失败', exc_info=True)
    return web.json_response(resp)


@routes.post('/v1/notify/test')
async def notify_test(request):
    raw_body = await request.read()
    if not raw_body or not raw_body.strip():
        payload = {}
    else:
        try:
            payload = json.loads(raw_body.decode('utf-8'))
        except Exception:
            raise web.HTTPBadRequest(text="Invalid JSON body")
        if not isinstance(payload, dict):
            raise web.HTTPBadRequest(text="Invalid request body")

    try:
        result = await asyncio.to_thread(send_test_email, payload or None)
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc))
    except Exception as exc:
        logger.warning(f"测试邮件发送失败: {exc}")
        return web.Response(status=502, text=f"测试邮件发送失败: {exc}")

    recipients = result.get('recipients', [])
    raw_refused = result.get('refused') or {}
    refused = {}
    if isinstance(raw_refused, dict):
        for addr, detail in raw_refused.items():
            if isinstance(detail, (tuple, list)) and len(detail) == 2:
                code, msg = detail
                msg_text = msg.decode('utf-8', errors='replace') if isinstance(msg, (bytes, bytearray)) else str(msg)
                refused[str(addr)] = [code, msg_text]
            elif isinstance(detail, (bytes, bytearray)):
                refused[str(addr)] = detail.decode('utf-8', errors='replace')
            else:
                refused[str(addr)] = str(detail)
    if refused:
        message = f"测试邮件已发送，但部分收件人被拒收: {', '.join(refused.keys())}"
    else:
        message = f"测试邮件已发送至 {', '.join(recipients)}"
    return web.json_response({
        "ok": True,
        "message": message,
        "recipients": recipients,
        "refused": refused,
    })


def _resolve_title_translate_request_cfg(payload: dict) -> dict:
    """结合数据库已存配置解析标题翻译测试/模型拉取请求，自动还原脱敏掩码 Key。"""
    stored_global: dict = {}
    stored_override: Optional[dict] = None
    streamer_id = payload.get('streamer_id')
    with SessionLocal() as db:
        try:
            record = db.execute(
                select(Configuration).where(Configuration.key == 'config')
            ).scalar_one_or_none()
            if record is not None:
                loaded = json.loads(record.value)
                if isinstance(loaded, dict):
                    stored_global = loaded
        except Exception:
            stored_global = {}
        if not stored_global and isinstance(config.data, dict):
            stored_global = {
                k: config.data[k]
                for k in _TITLE_TRANSLATE_CONFIG_KEYS
                if k in config.data
            }
        if streamer_id is not None and not isinstance(streamer_id, bool):
            try:
                ls = db.get(LiveStreamers, int(streamer_id))
                if ls is not None and isinstance(ls.override, dict):
                    stored_override = dict(ls.override)
            except (TypeError, ValueError):
                stored_override = None

    has_translate_payload = any(
        k in payload for k in _TITLE_TRANSLATE_CONFIG_KEYS
    )
    global_base = normalize_api_base(stored_global.get('title_translate_api_base') or '', strict=False)
    override_base = normalize_api_base(
        (stored_override or {}).get('title_translate_api_base') or '', strict=False
    )

    if streamer_id is not None:
        req_cfg = {
            k: stored_global[k]
            for k in _TITLE_TRANSLATE_CONFIG_KEYS
            if k in stored_global and stored_global[k] not in (None, '')
        }
        # 区分「未传字段」（保留已保存 override）与「显式清空字段」（回退全局配置，与保存行为一致）
        if isinstance(stored_override, dict):
            for k in _TITLE_TRANSLATE_CONFIG_KEYS:
                if k in payload and payload[k] in (None, ''):
                    continue
                if k in stored_override and stored_override[k] not in (None, ''):
                    req_cfg[k] = stored_override[k]
        for k in _TITLE_TRANSLATE_CONFIG_KEYS:
            if k in payload and payload[k] not in (None, ''):
                req_cfg[k] = payload[k]

        effective_base = normalize_api_base(req_cfg.get('title_translate_api_base') or '', strict=False)
        # 严格按 origin 绑定密钥，防止把旧/全局密钥转发到新切换的主机
        if 'title_translate_api_key' in payload and payload['title_translate_api_key'] not in (None, ''):
            submitted_key = payload['title_translate_api_key']
            stored_ov_key = (stored_override or {}).get('title_translate_api_key')
            stored_gl_key = stored_global.get('title_translate_api_key')
            if is_masked_api_key(submitted_key, stored_ov_key):
                ov_key_base = override_base or global_base
                req_cfg['title_translate_api_key'] = (
                    stored_ov_key if same_api_origin(effective_base, ov_key_base) else ''
                )
            elif is_masked_api_key(submitted_key, stored_gl_key):
                req_cfg['title_translate_api_key'] = (
                    stored_gl_key if same_api_origin(effective_base, global_base) else ''
                )
        else:
            # 未显式输入新密钥（省略或清空）：仅在与密钥来源同一 origin 时才允许继承已存密钥
            key_from_override = (
                'title_translate_api_key' not in payload
                and isinstance(stored_override, dict)
                and bool(str(stored_override.get('title_translate_api_key') or '').strip())
            )
            key_source_base = (override_base or global_base) if key_from_override else global_base
            if effective_base and not same_api_origin(effective_base, key_source_base):
                req_cfg['title_translate_api_key'] = ''
        return req_cfg

    if not has_translate_payload:
        return dict(stored_global)

    req_cfg = {
        k: payload[k]
        for k in _TITLE_TRANSLATE_CONFIG_KEYS
        if k in payload
    }
    effective_base = normalize_api_base(req_cfg.get('title_translate_api_base') or '', strict=False)
    submitted_key = req_cfg.get('title_translate_api_key')
    stored_gl_key = stored_global.get('title_translate_api_key')
    if is_masked_api_key(submitted_key, stored_gl_key):
        if same_api_origin(effective_base, global_base):
            req_cfg['title_translate_api_key'] = stored_gl_key
        else:
            req_cfg['title_translate_api_key'] = ''
    return req_cfg


@routes.post('/v1/title-translate/models')
async def title_translate_models(request):
    raw_body = await request.read()
    if not raw_body or not raw_body.strip():
        payload = {}
    else:
        try:
            payload = json.loads(raw_body.decode('utf-8'))
        except Exception:
            raise web.HTTPBadRequest(text="Invalid JSON body")
        if not isinstance(payload, dict):
            raise web.HTTPBadRequest(text="Invalid request body")

    req_cfg = await asyncio.to_thread(_resolve_title_translate_request_cfg, payload)
    try:
        result = await asyncio.to_thread(fetch_upstream_models, req_cfg)
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc))
    except Exception as exc:
        logger.warning("获取标题翻译上游模型列表失败: %s", exc)
        return web.Response(status=502, text=f"获取上游模型列表失败: {exc}")
    return web.json_response(result)


@routes.post('/v1/title-translate/test')
async def title_translate_test(request):
    raw_body = await request.read()
    if not raw_body or not raw_body.strip():
        payload = {}
    else:
        try:
            payload = json.loads(raw_body.decode('utf-8'))
        except Exception:
            raise web.HTTPBadRequest(text="Invalid JSON body")
        if not isinstance(payload, dict):
            raise web.HTTPBadRequest(text="Invalid request body")

    sample_title = payload.get('sample_title')
    if sample_title is not None and not isinstance(sample_title, str):
        raise web.HTTPBadRequest(text="sample_title 必须为字符串")

    req_cfg = await asyncio.to_thread(_resolve_title_translate_request_cfg, payload)
    try:
        result = await asyncio.to_thread(test_title_translate, req_cfg, sample_title)
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc))
    except Exception as exc:
        logger.warning("标题翻译连通性测试失败: %s", exc)
        return web.Response(status=502, text=f"标题翻译连通性测试失败: {exc}")
    return web.json_response(result)


def _validate_upload_request_paths(files: list, cover_path) -> tuple[list[str], Optional[str]]:
    validated_files = [_validate_safe_upload_path(f) for f in files]
    validated_cover = None
    if cover_path not in (None, ''):
        validated_cover = _validate_safe_cover_path(cover_path)
    return validated_files, validated_cover


@routes.post('/v1/uploads')
async def m_upload(request):
    from ..uploader import biliup_uploader
    json_data = await _parse_json_dict(request)
    files = json_data.get('files')
    params = json_data.get('params')
    if not isinstance(files, list) or not files or not isinstance(params, dict):
        raise web.HTTPBadRequest(text="Missing files or params")
    upload_params = dict(params)
    raw_cover_path = upload_params.get('cover_path') if 'cover_path' in upload_params else None
    validated_files, validated_cover = await asyncio.to_thread(
        _validate_upload_request_paths, files, raw_cover_path
    )
    if 'cover_path' in upload_params and upload_params['cover_path'] not in (None, ''):
        upload_params['cover_path'] = validated_cover
    if not upload_params.get('uploader'):
        upload_params['uploader'] = 'biliup-rs'
    upload_params['name'] = upload_params.get('template_name') or upload_params.get('name') or 'manual_upload'
    threading.Thread(target=biliup_uploader, args=(validated_files, upload_params)).start()
    return web.json_response({'status': 'ok'})


@routes.post('/v1/dump')
async def dump_config(request):
    try:
        json_data = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text="Invalid JSON body")
    if not isinstance(json_data, dict) or 'path' not in json_data:
        raise web.HTTPBadRequest(text="Missing required path parameter")
    try:
        safe_path, _ = resolve_safe_dump_path(json_data['path'])
    except DumpPathError as exc:
        if exc.status_code == 403:
            raise web.HTTPForbidden(text=str(exc))
        raise web.HTTPBadRequest(text=str(exc))
    with SessionLocal() as db:
        config.load_from_db(db)
    try:
        file = config.dump(safe_path)
    except DumpPathError as exc:
        if exc.status_code == 403:
            raise web.HTTPForbidden(text=str(exc))
        raise web.HTTPBadRequest(text=str(exc))
    except OSError as exc:
        if exc.errno == errno.ENAMETOOLONG:
            raise web.HTTPBadRequest(text="导出文件路径或文件名过长")
        raise
    return web.json_response({'path': file})


@routes.get('/v1/status')
async def app_status(request):
    from biliup.app import context
    from biliup import __version__
    res = {
        'version': __version__,
        'url_upload_count': context.get('url_upload_count', {}),
        'upload_filename': context.get('upload_filename', []),
        'file_upload_count': context.get('file_upload_count', {}),
        'sync_downloader_map': context.get('sync_downloader_map', {}),
    }
    return web.json_response(res)


def _fetch_pre_archive(path: str):
    cookies = _load_cookies_from_file(path)
    with _bili_client() as bili:
        return bili.tid_archive(cookies)


@routes.get('/bili/archive/pre')
async def pre_archive(request):
    with SessionLocal() as db:
        paths = [
            conf.value
            for conf in db.scalars(
                select(Configuration).where(Configuration.key == 'bilibili-cookies')
            )
        ]
    if not paths:
        return web.json_response(
            {
                "status": 400,
                "code": "NO_ACCOUNT",
                "error": "尚未绑定 B 站投稿账号",
                "data": {"typelist": []},
            },
            status=400,
        )
    cookie_invalid_or_expired = False
    unexpected_error = False
    for path in paths:
        try:
            res = await asyncio.to_thread(_fetch_pre_archive, path)
            if isinstance(res, dict) and res.get('code') == 0:
                return web.json_response(res)
            cookie_invalid_or_expired = True
            logger.warning('pre_archive returned non-zero code for %s: %s', path, res)
        except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
            cookie_invalid_or_expired = True
            logger.warning('pre_archive unusable cookie %s: %s', path, exc)
            continue
        except Exception:
            unexpected_error = True
            logger.exception('pre_archive')
            continue
    if unexpected_error and not cookie_invalid_or_expired:
        return web.json_response(
            {
                "status": 500,
                "code": "ARCHIVE_PRE_FAILED",
                "error": "获取分区信息失败",
            },
            status=500,
        )
    return web.json_response(
        {
            "status": 422,
            "code": "INVALID_COOKIE",
            "error": "已绑定的 B 站 Cookie 文件均已失效或不存在，请重新登录",
            "data": {"typelist": []},
        },
        status=422,
    )


def _fetch_seasons(file: str):
    try:
        cookies = _load_cookies_from_file(file)
    except (FileNotFoundError, json.JSONDecodeError, ValueError) as exc:
        raise _InvalidCookieError(str(exc)) from exc
    if not cookies:
        raise _InvalidCookieError(f"Empty cookie file: {file}")
    with _bili_client() as bili:
        requests.utils.add_dict_to_cookiejar(bili._BiliBili__session.cookies, cookies)
        seasons_data = bili.list_seasons()
    if not isinstance(seasons_data, dict):
        return []
    raw_seasons = seasons_data.get('seasons')
    if not isinstance(raw_seasons, list):
        return []
    result = []
    for item in raw_seasons:
        if not isinstance(item, dict):
            continue
        season = item.get('season')
        if not isinstance(season, dict):
            season = {}
        sections_wrap = item.get('sections')
        sections = sections_wrap.get('sections') if isinstance(sections_wrap, dict) else []
        if not isinstance(sections, list):
            sections = []
        first_section = sections[0] if sections and isinstance(sections[0], dict) else None
        section_id = first_section.get('id') if first_section else None
        result.append({
            'season_id': season.get('id'),
            'title': season.get('title', ''),
            'section_id': section_id,
        })
    return result


@routes.get('/bili/seasons')
async def get_seasons(request):
    """获取用户的合集列表，需要传入 user cookie 文件路径"""
    file = request.query.get('user')
    if not file:
        return web.json_response({"status": 400, 'error': "缺少 user 参数"}, status=400)
    if not _is_registered_cookie_file(file):
        return web.json_response({"status": 403, 'error': "未登记的 Cookie 文件路径"}, status=403)
    try:
        result = await asyncio.to_thread(_fetch_seasons, file)
        return web.json_response(result)
    except _InvalidCookieError as exc:
        logger.warning('get_seasons unusable cookie %s: %s', file, exc)
        return web.json_response(
            {
                "status": 422,
                "code": "INVALID_COOKIE",
                "error": "B 站 Cookie 文件不存在、格式损坏或已失效，请重新登录",
            },
            status=422,
        )
    except requests.Timeout:
        logger.warning('get_seasons timeout for user=%s', file)
        return web.json_response({"status": 504, 'error': "请求上游超时"}, status=504)
    except Exception as e:
        if _is_bili_cookie_error(e):
            logger.warning('get_seasons cookie expired or unauthorized for %s: %s', file, e)
            return web.json_response(
                {
                    "status": 422,
                    "code": "INVALID_COOKIE",
                    "error": "B 站登录状态已失效，请重新登录",
                },
                status=422,
            )
        logger.exception('get_seasons')
        return web.json_response({"status": 500, 'error': str(e)}, status=500)


def _fetch_myinfo(file: str):
    cookies = _load_cookies_from_file(file)
    with _bili_client() as bili:
        return bili.myinfo(cookies)


@routes.get('/bili/space/myinfo')
async def myinfo(request):
    file = request.query.get('user')
    if not file:
        return web.json_response({"status": 400, 'error': "缺少 user 参数"}, status=400)
    if not _is_registered_cookie_file(file):
        return web.json_response({"status": 403, 'error': "未登记的 Cookie 文件路径"}, status=403)
    try:
        res = await asyncio.to_thread(_fetch_myinfo, file)
        return web.json_response(res)
    except FileNotFoundError:
        return web.json_response({"status": 500, 'error': f"{file} 文件不存在"}, status=500)
    except requests.Timeout:
        logger.warning('myinfo timeout for user=%s', file)
        return web.json_response({"status": 504, 'error': "请求上游超时"}, status=504)
    except Exception as e:
        logger.exception('myinfo')
        return web.json_response({"status": 500, 'error': str(e)}, status=500)


@routes.get('/bili/proxy')
async def proxy(request):
    raw_url = request.query.get('url')
    if not raw_url:
        raise web.HTTPBadRequest(reason="Missing url parameter")
    url = raw_url
    parsed_url = urlparse(url)

    if (
        parsed_url.scheme not in ('http', 'https')
        or not parsed_url.hostname
        or not parsed_url.hostname.lower().endswith('.hdslb.com')
        or parsed_url.username
        or parsed_url.password
    ):
        raise web.HTTPForbidden(reason="Access to the requested domain or scheme is forbidden")

    timeout = ClientTimeout(total=15)
    async with ClientSession(timeout=timeout) as session:
        try:
            async with session.get(url, allow_redirects=False) as response:
                content_length = response.headers.get('Content-Length')
                if content_length is not None:
                    try:
                        if int(content_length) > MAX_PROXY_BODY_SIZE:
                            raise web.HTTPRequestEntityTooLarge(
                                max_size=MAX_PROXY_BODY_SIZE,
                                actual_size=int(content_length),
                            )
                    except ValueError:
                        pass

                chunks = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    chunks.extend(chunk)
                    if len(chunks) > MAX_PROXY_BODY_SIZE:
                        raise web.HTTPRequestEntityTooLarge(
                            max_size=MAX_PROXY_BODY_SIZE,
                            actual_size=len(chunks),
                        )

                resp_headers = {}
                content_type = response.headers.get('Content-Type')
                if content_type:
                    resp_headers['Content-Type'] = content_type
                return web.Response(body=bytes(chunks), status=response.status, headers=resp_headers or None)
        except web.HTTPException:
            raise
        except asyncio.TimeoutError:
            raise web.HTTPGatewayTimeout(reason="Upstream request timed out")
        except Exception as e:
            raise web.HTTPBadRequest(reason=str(e))


def read_last_n_lines(file_path, n=50):
    """高效读取文件最后n行，避免一次性读取整个文件"""
    with open(file_path, 'rb') as f:
        # 设置初始偏移量和缓冲区大小
        file_size = f.seek(0, os.SEEK_END)
        block_size = 1024
        data = b''
        lines = []

        while file_size > 0 and len(lines) <= n:
            # 计算要读取的字节数
            read_size = min(block_size, file_size)
            f.seek(file_size - read_size)
            buffer = f.read(read_size)
            data = buffer + data
            file_size -= read_size
            lines = data.splitlines()

        # 只保留最后 n 行，并解码为字符串列表
        return [line.decode('utf-8', errors='replace') for line in lines[-n:]]


WS_LOG_MAX_CHUNK_BYTES = 1024 * 1024  # 单次增量读取上限（1MB），避免超长无换行日志耗尽内存


def _utf8_safe_prefix_len(data: bytes) -> int:
    """返回不包含末尾被截断多字节 UTF-8 序列的前缀长度（最多回退 3 字节）。"""
    length = len(data)
    if length == 0:
        return 0
    start = length - 1
    while start >= max(0, length - 4) and (data[start] & 0xC0) == 0x80:
        start -= 1
    if start < 0:
        return length
    lead = data[start]
    if lead < 0x80:
        expected = 1
    elif (lead & 0xE0) == 0xC0:
        expected = 2
    elif (lead & 0xF0) == 0xE0:
        expected = 3
    elif (lead & 0xF8) == 0xF0:
        expected = 4
    else:
        return length
    if length - start < expected:
        return start
    return length


def _read_last_n_complete_lines(file_path, n=50):
    """单次二进制读取最后 n 行完整日志（仅消费到最后一个换行符边界），
    返回 (lines, consumed_offset, observed_size, file_id)。"""
    with open(file_path, 'rb') as f:
        st = os.fstat(f.fileno())
        observed_size = st.st_size
        file_id = (st.st_dev, st.st_ino)
        if observed_size == 0:
            return [], 0, 0, file_id

        block_size = 4096
        pos = observed_size
        consumed_offset = 0
        while pos > 0:
            read_size = min(block_size, pos)
            pos -= read_size
            f.seek(pos)
            chunk = f.read(read_size)
            nl_idx = chunk.rfind(b'\n')
            if nl_idx != -1:
                consumed_offset = pos + nl_idx + 1
                break

        if consumed_offset == 0:
            return [], 0, observed_size, file_id

        read_pos = consumed_offset
        chunks = []
        newline_count = 0
        total_read = 0
        max_scan_bytes = WS_LOG_MAX_CHUNK_BYTES * 4
        while read_pos > 0 and newline_count <= n and total_read < max_scan_bytes:
            read_size = min(block_size, read_pos, max_scan_bytes - total_read)
            read_pos -= read_size
            f.seek(read_pos)
            chunk = f.read(read_size)
            chunks.append(chunk)
            total_read += len(chunk)
            newline_count += chunk.count(b'\n')

        data = b''.join(reversed(chunks))
        if read_pos > 0:
            # 触及倒序扫描上限时，丢弃首个换行符前可能不完整的截断残片
            first_nl = data.find(b'\n')
            if first_nl != -1:
                data = data[first_nl + 1:]
            else:
                return [f"[日志行超过扫描上限已截断] {data.decode('utf-8', errors='replace')}"], consumed_offset, observed_size, file_id
        lines = data.splitlines()
        return [line.decode('utf-8', errors='replace') for line in lines[-n:]], consumed_offset, observed_size, file_id


@routes.get('/v1/youtube/tools/status')
async def youtube_tools_status(request):
    from biliup.common.youtube_tools import get_youtube_tools_status
    try:
        result = await asyncio.to_thread(get_youtube_tools_status, config.data)
        return web.json_response(result)
    except Exception:
        logger.exception('获取 YouTube 工具状态失败')
        return web.json_response({'error': '获取 YouTube 工具状态失败，请查看服务端日志'}, status=500)


@routes.post('/v1/youtube/yt-dlp/check-update')
@routes.get('/v1/youtube/yt-dlp/check-update')
async def youtube_check_yt_dlp_update(request):
    from biliup.common.youtube_tools import check_yt_dlp_update, validate_proxy_url
    cfg = dict(config.data)
    if request.method == 'POST':
        try:
            body = await request.json()
        except Exception:
            body = None
        if isinstance(body, dict) and 'proxy' in body:
            raw_proxy = str(body.get('proxy') or '').strip()
            try:
                validated = validate_proxy_url(raw_proxy)
            except ValueError as e:
                return web.json_response({'error': str(e)}, status=400)
            cfg['youtube_tool_proxy'] = validated or ''
    elif 'proxy' in request.query:
        return web.json_response(
            {'error': '请使用 POST JSON 请求体传递 proxy 参数，避免代理凭据写入访问日志'},
            status=400,
        )
    try:
        result = await asyncio.to_thread(check_yt_dlp_update, cfg)
        return web.json_response(result)
    except Exception:
        logger.exception('检查 yt-dlp 更新失败')
        return web.json_response({'error': '检查 yt-dlp 更新失败，请检查网络连接或代理设置并查看服务端日志'}, status=502)


@routes.post('/v1/youtube/yt-dlp/update')
async def youtube_update_yt_dlp(request):
    from biliup.common.youtube_tools import update_yt_dlp, validate_proxy_url
    cfg = dict(config.data)
    try:
        body = await request.json()
    except Exception:
        body = None
    if isinstance(body, dict) and 'proxy' in body:
        raw_proxy = str(body.get('proxy') or '').strip()
        try:
            validated = validate_proxy_url(raw_proxy)
        except ValueError as e:
            return web.json_response({'error': str(e)}, status=400)
        cfg['youtube_tool_proxy'] = validated or ''
    try:
        result = await asyncio.to_thread(update_yt_dlp, cfg)
        return web.json_response(result)
    except Exception:
        logger.exception('更新 yt-dlp 失败')
        return web.json_response({'error': '更新 yt-dlp 失败，请检查网络连接或代理设置并查看服务端日志'}, status=502)


@routes.get('/v1/static-token')
async def get_static_token(request):
    """签发仅限单文件短时有效的静态资源访问令牌（用于视频播放）"""
    filename = request.query.get('file', '')
    if not filename or '/' in filename or '\\' in filename or filename in ('.', '..') or '\x00' in filename:
        return web.json_response({"status": 400, 'error': "非法文件名"}, status=400)
    if not request.app.get(APP_PASSWORD_KEY):
        return web.json_response({"token": None})
    token = generate_static_token(request.app[APP_STATIC_TOKEN_SECRET_KEY], filename)
    return web.json_response({"token": token})


@routes.get('/ws/logs')
async def websocket_logs(request):
    app_password = request.app[APP_PASSWORD_KEY] if APP_PASSWORD_KEY in request.app else GLOBAL_PASSWORD
    if app_password:
        auth_value = request.query.get('authorization') or request.headers.get('Authorization', '')
        if not auth_value or not check_access({'biliup': app_password}, auth_value):
            raise web.HTTPUnauthorized(reason="Unauthorized")

    ws = web.WebSocketResponse()
    try:
        await ws.prepare(request)
    except ConnectionResetError as e:
        logger.warning(e)
        return ws

    ws_logs = request.app.get(WS_LOGS_KEY)
    if ws_logs is not None:
        ws_logs.add(ws)

    file_param = request.query.get('file', 'ds_update.log')
    try:
        # 安全检查：限制只能查看特定的日志文件
        allowed_files = ['ds_update.log', 'download.log', 'mesio.log', 'upload.log']
        if file_param not in allowed_files:
            await ws.send_str(f"不允许访问请求的文件: {file_param}")
            await ws.close()
            return ws

        log_file = file_param

        # 发送初始内容（最后50行完整日志）；文件尚未生成时保持连接等待写入
        file_exists = False
        file_size = 0
        last_observed_size = 0
        file_id = (0, 0)
        try:
            last_lines, file_size, last_observed_size, file_id = _read_last_n_complete_lines(log_file, 50)
            file_exists = True
            for line in last_lines:
                if ws.closed:
                    return ws
                await ws.send_str(line)
        except FileNotFoundError:
            if not ws.closed:
                await ws.send_str(f"日志文件 {log_file} 尚未生成，正在等待写入...")
        except Exception as e:
            if not ws.closed:
                await ws.send_str(f"读取日志文件错误: {str(e)}")
            logger.exception(f"读取日志文件错误: {str(e)}")
            await ws.close()
            return ws

        # 监控文件变化并发送新内容
        try:
            while not ws.closed:
                poll_deadline = time.monotonic() + 0.5
                should_exit = False
                while not ws.closed:
                    remaining = poll_deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        # 使用带超时的接收消息，可以检测客户端是否发送关闭请求
                        msg = await asyncio.wait_for(ws.receive(), timeout=remaining)

                        # 如果客户端发送关闭请求，正常响应并退出循环
                        if msg.type in (web.WSMsgType.CLOSE, web.WSMsgType.CLOSING, web.WSMsgType.CLOSED):
                            if not ws.closed:
                                await ws.close()
                            should_exit = True
                            break
                        elif msg.type == web.WSMsgType.ERROR:
                            logger.error(f"WebSocket连接错误: {ws.exception()}")
                            should_exit = True
                            break
                    except asyncio.TimeoutError:
                        # 超时只是表示客户端没有发送消息，不是错误
                        break

                # 检查连接是否关闭
                if should_exit or ws.closed:
                    logger.debug("WebSocket连接已关闭")
                    break

                # 检查文件是否存在并获取元信息（轮转瞬间或尚未创建时保持连接继续等待）
                try:
                    st = os.stat(log_file)
                except FileNotFoundError:
                    if file_exists:
                        file_exists = False
                        file_size = 0
                        last_observed_size = 0
                        file_id = (0, 0)
                    continue

                if not file_exists:
                    try:
                        last_lines, file_size, last_observed_size, file_id = _read_last_n_complete_lines(log_file, 50)
                    except FileNotFoundError:
                        continue
                    file_exists = True
                    for line in last_lines:
                        if ws.closed:
                            break
                        await ws.send_str(line)
                    continue

                current_size = st.st_size
                current_id = (st.st_dev, st.st_ino)
                file_replaced = file_id[1] != 0 and current_id != file_id

                # 如果文件被截断或发生轮转替换，重新读取最后50行完整日志
                if file_replaced or current_size < last_observed_size or current_size < file_size:
                    if ws.closed:
                        break
                    await ws.send_str("日志文件被截断，重新加载...")
                    try:
                        last_lines, file_size, last_observed_size, file_id = _read_last_n_complete_lines(log_file, 50)
                    except FileNotFoundError:
                        file_exists = False
                        file_size = 0
                        last_observed_size = 0
                        file_id = (0, 0)
                        continue
                    for line in last_lines:
                        if ws.closed:
                            break
                        await ws.send_str(line)
                    continue

                last_observed_size = current_size

                # 如果文件增长，按二进制逐块增量读取到最后一个换行符边界，避免多字节 UTF-8 半截写入报错
                if current_size > file_size:
                    lines_to_send = []
                    try:
                        with open(log_file, 'rb') as f:
                            f.seek(file_size)
                            raw_data = f.read(WS_LOG_MAX_CHUNK_BYTES)
                            last_newline = raw_data.rfind(b'\n')
                            if last_newline != -1:
                                consume_len = last_newline + 1
                                f.seek(file_size + consume_len)
                                file_size = f.tell()
                                complete_bytes = raw_data[:consume_len]
                                lines_to_send = complete_bytes.decode('utf-8', errors='replace').splitlines()
                            elif len(raw_data) >= WS_LOG_MAX_CHUNK_BYTES:
                                safe_len = _utf8_safe_prefix_len(raw_data)
                                if safe_len == 0:
                                    safe_len = len(raw_data)
                                f.seek(file_size + safe_len)
                                file_size = f.tell()
                                lines_to_send = [raw_data[:safe_len].decode('utf-8', errors='replace')]
                    except FileNotFoundError:
                        file_exists = False
                        file_size = 0
                        last_observed_size = 0
                        file_id = (0, 0)
                        continue
                    for line in lines_to_send:
                        if ws.closed:
                            break
                        await ws.send_str(line)
        except Exception as e:
            if not ws.closed:
                logger.exception(f"websocket_logs错误: {str(e)}")
                try:
                    await ws.send_str(f"监控日志文件错误: {str(e)}")
                except Exception:
                    pass
    finally:
        if ws_logs is not None:
            ws_logs.discard(ws)
        # 确保在所有情况下连接都被正确关闭
        if not ws.closed:
            try:
                await ws.close()
            except Exception:
                pass
        logger.debug(f"WebSocket日志会话结束: {file_param}")

    return ws


def find_all_folders(directory):
    result = []
    for foldername, subfolders, filenames in os.walk(directory):
        for subfolder in subfolders:
            result.append(os.path.relpath(os.path.join(foldername, subfolder), directory))
    return result


def create_app(password=None, static_dir=None):
    app = web.Application()
    app.add_routes(routes)
    app.add_routes([web.static('/static', '.', show_index=False)])
    if static_dir:
        app.add_routes([web.static('/', static_dir, show_index=False)])
    else:
        public_dir = pathlib.Path(files('biliup.web').joinpath('public'))
        if public_dir.exists():
            res = []
            for fdir in public_dir.glob('**/*.html'):
                fname = fdir.relative_to(public_dir)

                def _copy(fname):
                    async def static_view(request):
                        return web.FileResponse(public_dir.joinpath(fname))

                    return static_view

                res.append(web.get('/' + str(fname.with_suffix('')).replace('\\', '/'), _copy(fname)))
            res.append(web.static('/', public_dir))
            app.add_routes(res)

    app[APP_PASSWORD_KEY] = password or None
    app[APP_STATIC_TOKEN_SECRET_KEY] = secrets.token_bytes(32)
    app[WS_LOGS_KEY] = set()
    if password:
        # 保护API及静态文件下载路径，不保护前端页面路由；/static/ 允许凭单文件短时签名 ?token= 访问
        app.middlewares.append(
            basic_auth_middleware(
                ('/api/', '/url-status', '/v1/', '/bili/', '/static/'),
                {'biliup': password},
                token_validator=_validate_static_token,
            )
        )

    cors = aiohttp_cors.setup(app, defaults={
        "*": aiohttp_cors.ResourceOptions(
            allow_credentials=True,
            allow_methods="*",
            expose_headers="*",
            allow_headers="*"
        )
    })

    for route in list(app.router.routes()):
        cors.add(route)

    setup_middlewares(app)

    async def _on_shutdown_ws_logs(_app):
        ws_set = list(_app.get(WS_LOGS_KEY, ()))
        if not ws_set:
            return

        async def _close_one(ws_conn):
            if ws_conn.closed:
                return
            try:
                await asyncio.wait_for(
                    ws_conn.close(code=WSCloseCode.GOING_AWAY, message=b'Server shutdown'),
                    timeout=1.0,
                )
            except Exception as exc:
                logger.debug('停机关闭 WebSocket 日志连接结束: %s', exc)

        await asyncio.gather(*(_close_one(ws_conn) for ws_conn in ws_set), return_exceptions=True)

    app.on_shutdown.append(_on_shutdown_ws_logs)

    async def _on_cleanup(_app):
        _shutdown_qr_pool()
        yt_tools = sys.modules.get('biliup.common.youtube_tools')
        if yt_tools is not None and hasattr(yt_tools, '_cleanup_managed_processes'):
            yt_tools._cleanup_managed_processes()

    app.on_cleanup.append(_on_cleanup)
    return app


async def service(args):
    password = getattr(args, 'password', None)
    set_global_password(password or None)
    app = create_app(password=password, static_dir=getattr(args, 'static_dir', None))

    if args.no_access_log:
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=5.0)
    else:
        runner = web.AppRunner(app, shutdown_timeout=5.0)
    await runner.setup()
    try:
        site = web.TCPSite(runner, host=args.host, port=args.port)
        await site.start()
        log_startup(args.host, args.port)
    except BaseException:
        await runner.cleanup()
        raise
    return runner


async def handle_404(request):
    not_found_path = pathlib.Path(files('biliup.web').joinpath('public').joinpath('404.html'))
    if not_found_path.is_file():
        return web.FileResponse(not_found_path, status=404)
    return web.Response(status=404, text='Not Found')


async def handle_500(request):
    return web.json_response({"status": 500, 'error': "Error handling request"}, status=500)


_API_404_PASSTHROUGH_PREFIXES = ('/v1/', '/api/', '/bili/', '/ws/')


def create_error_middleware(overrides):
    @web.middleware
    async def error_middleware(request, handler):
        try:
            return await handler(request)
        except web.HTTPException as ex:
            if ex.status == 404 and request.path.startswith(_API_404_PASSTHROUGH_PREFIXES):
                raise
            override = overrides.get(ex.status)
            if override:
                return await override(request)

            raise
        except Exception:
            request.protocol.logger.exception("Error handling request")
            return await overrides[500](request)

    return error_middleware


def setup_middlewares(app):
    @web.middleware
    async def file_type_check_middleware(request, handler):
        allowed_extensions = {'.mp4', '.flv', '.3gp', '.webm', '.mkv', '.ts', '.xml', '.log'}

        if request.path.startswith('/static/'):
            filename = request.match_info.get('filename')
            if filename:
                _, extension = os.path.splitext(filename)
                if extension.lower() not in allowed_extensions:
                    raise web.HTTPForbidden(reason="File type not allowed")
        return await handler(request)

    error_middleware = create_error_middleware({
        404: handle_404,
        500: handle_500,
    })
    app.middlewares.append(error_middleware)
    app.middlewares.append(file_type_check_middleware)


def log_startup(host, port) -> None:
    """Show information about the address when starting the server."""
    messages = ['WebUI 已启动，请浏览器访问']
    host = host if host else "0.0.0.0"
    scheme = "http"
    display_hostname = host

    if host in {"0.0.0.0", "::"}:
        messages.append(f" * Running on all addresses ({host})")
        if host == "0.0.0.0":
            localhost = "127.0.0.1"
            display_hostname = get_interface_ip(socket.AF_INET)
        else:
            localhost = "[::1]"
            display_hostname = get_interface_ip(socket.AF_INET6)

        messages.append(f" * Running on {scheme}://{localhost}:{port}")

    if ":" in display_hostname:
        display_hostname = f"[{display_hostname}]"

    messages.append(f" * Running on {scheme}://{display_hostname}:{port}")

    print("\n".join(messages))


def get_interface_ip(family: socket.AddressFamily) -> str:
    """Get the IP address of an external interface. Used when binding to
    0.0.0.0 or ::1 to show a more useful URL.

    :meta private:
    """
    # arbitrary private address
    host = "fd31:f903:5ab5:1::1" if family == socket.AF_INET6 else "10.253.155.219"

    with socket.socket(family, socket.SOCK_DGRAM) as s:
        try:
            s.connect((host, 58162))
        except OSError:
            return "::1" if family == socket.AF_INET6 else "127.0.0.1"

        return s.getsockname()[0]  # type: ignore
