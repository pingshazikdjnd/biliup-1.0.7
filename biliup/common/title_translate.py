"""YouTube 视频上传前标题自动翻译与精简（OpenAI 兼容协议）。

设计要点：
- 仅在上传前格式化标题阶段调用，不介入本地录制/落盘文件名生成。
- 当前仅对 YouTube URL（youtube.com / youtu.be）生效。
- 优先只翻译模板中的 `{title}` 占位符，按 `80 - 前缀长度` 分配字数预算，保留前缀与日期模板不被改动。
- 翻译成功或超长截断兜底时，将原始外文标题写入视频简介最前面（去重，避免重复写入）。
- 使用线程安全进程内 LRU 缓存，避免同场多 P 或重试重复调用；任何异常静默降级为原标题 `[:80]`。
- 严禁在日志或错误消息中明文输出 `api_key`，并提供接口层掩码与回填工具。
"""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import urlparse

import httpx

logger = logging.getLogger('biliup')

MAX_BILI_TITLE_LEN = 80
MAX_BILI_DESC_LEN = 2000
MAX_PREFIX_OVERHEAD_FOR_PLACEHOLDER = 70
DEFAULT_TIMEOUT = 10.0
MIN_TIMEOUT = 1.0
MAX_TIMEOUT = 300.0
DEFAULT_MODE = 'on_overflow'
VALID_MODES = frozenset({'on_overflow', 'always'})
DEFAULT_CACHE_MAXSIZE = 512

TITLE_TRANSLATE_CONFIG_KEYS = (
    'title_translate_enabled',
    'title_translate_api_base',
    'title_translate_api_key',
    'title_translate_model',
    'title_translate_mode',
    'title_translate_prompt',
    'title_translate_timeout',
)

DEFAULT_SYSTEM_PROMPT = (
    "你是一个专业的 B 站视频标题翻译与精简助手。"
    "请将用户提供的视频标题翻译为自然、准确、简洁的简体中文，并严格遵守以下要求：\n"
    "1. 仅输出最终的单行中文标题本身，不要包含任何引号、解释说明、前缀或序号。\n"
    "2. 保留必要的游戏名、人名、品牌名、版本号等专有名词。\n"
    "3. 最终结果必须严格控制在目标字数上限以内。"
)

DEFAULT_TEST_SAMPLE_TITLE = (
    "Building an Entire Home Server From Scratch With Old Laptop Parts - "
    "Full 2026 Step-by-Step Guide & Performance Benchmarks"
)

_NON_CHINESE_FOREIGN_SCRIPT_RE = re.compile(
    r'[\u3040-\u309f\u30a0-\u30ff\uff66-\uff9f'  # Japanese Kana
    r'\uac00-\ud7af\u1100-\u11ff\u3130-\u318f'  # Korean Hangul
    r'\u0400-\u04ff'  # Cyrillic
    r'\u0370-\u03ff'  # Greek
    r'\u0600-\u06ff'  # Arabic
    r'\u0e00-\u0e7f'  # Thai
    r'\u0900-\u097f]'  # Devanagari
)
_CJK_IDEOGRAPH_RE = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff]')
_LATIN_LETTER_RE = re.compile(r'[A-Za-z\u00c0-\u024f]')
_THINK_BLOCK_RE = re.compile(r'<think>.*?</think>', re.DOTALL | re.IGNORECASE)
_UNCLOSED_THINK_RE = re.compile(r'<think>.*$', re.DOTALL | re.IGNORECASE)
_CONTROL_WHITESPACE_RE = re.compile(r'[\x00-\x1f\x7f\u2028\u2029]+')
_MULTI_SPACE_RE = re.compile(r'\s+')
_EDGE_STRIP_CHARS = ' \t\n\r"\'\u201c\u201d\u2018\u2019`'

_cache_lock = threading.Lock()
_translation_cache: "OrderedDict[Tuple[Any, ...], str]" = OrderedDict()
_inflight_events: Dict[Tuple[Any, ...], threading.Event] = {}


def clear_translation_cache() -> None:
    """清空进程内标题翻译缓存（主要供测试使用）。"""
    with _cache_lock:
        _translation_cache.clear()
        for ev in _inflight_events.values():
            ev.set()
        _inflight_events.clear()


def _get_ssl_verify():
    try:
        from biliup.common.util import _ssl_context
        return _ssl_context
    except Exception:
        return True


def _cache_get(key: Tuple[Any, ...]) -> Optional[str]:
    with _cache_lock:
        val = _translation_cache.get(key)
        if val is not None:
            _translation_cache.move_to_end(key)
        return val


def _cache_set(key: Tuple[Any, ...], value: str, maxsize: int = DEFAULT_CACHE_MAXSIZE) -> None:
    if not value:
        return
    with _cache_lock:
        _translation_cache[key] = value
        _translation_cache.move_to_end(key)
        while len(_translation_cache) > maxsize:
            _translation_cache.popitem(last=False)


def parse_bool_flag(val: Any, *, default: bool = False) -> bool:
    if val is None or val == '':
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, int) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        norm = val.strip().lower()
        if norm in ('true', '1', 'yes', 'on'):
            return True
        if norm in ('false', '0', 'no', 'off'):
            return False
    return bool(val)


def is_youtube_url(url: Any) -> bool:
    """判断 URL（或 URL 列表）是否指向 YouTube。"""
    if not url:
        return False
    if isinstance(url, (list, tuple, set)):
        return any(is_youtube_url(item) for item in url)
    if not isinstance(url, str):
        return False
    raw = url.strip()
    if not raw:
        return False
    try:
        parsed = urlparse(raw)
    except Exception:
        return False
    if parsed.scheme.lower() not in ('http', 'https'):
        return False
    host = (parsed.hostname or '').strip().lower().rstrip('.')
    if not host:
        return False
    return (
        host == 'youtu.be'
        or host == 'youtube.com'
        or host.endswith('.youtube.com')
        or host == 'youtube-nocookie.com'
        or host.endswith('.youtube-nocookie.com')
    )


def is_foreign_title(text: Any) -> bool:
    """启发式判断标题是否为外文标题（用于 always 模式，避免含少量英文词的中文标题误触发）。"""
    if not isinstance(text, str):
        return False
    s = text.strip()
    if not s:
        return False
    if _NON_CHINESE_FOREIGN_SCRIPT_RE.search(s):
        return True
    cjk_count = len(_CJK_IDEOGRAPH_RE.findall(s))
    latin_count = len(_LATIN_LETTER_RE.findall(s))
    if latin_count == 0:
        return False
    if cjk_count == 0:
        return latin_count >= 2
    total_letters = cjk_count + latin_count
    return latin_count >= 12 and (cjk_count / total_letters) < 0.25


def mask_api_key(key: Any) -> str:
    """生成用于 WebUI 展示与脱敏回传比对的掩码占位符。"""
    if not isinstance(key, str):
        return ''
    s = key.strip()
    if not s:
        return ''
    if len(s) <= 8:
        return '****'
    return f'{s[:3]}****{s[-4:]}'


def is_masked_api_key(candidate: Any, stored_key: Any) -> bool:
    """判断提交的 api_key 是否等于已存储明文 Key 的脱敏掩码。"""
    if not isinstance(candidate, str) or not isinstance(stored_key, str):
        return False
    stored_clean = stored_key.strip()
    if not stored_clean:
        return False
    return candidate.strip() == mask_api_key(stored_clean)


def redact_title_translate_api_key(mapping: Any) -> Any:
    """返回浅拷贝并将其中非空 `title_translate_api_key` 替换为脱敏掩码。"""
    if not isinstance(mapping, dict):
        return mapping
    if 'title_translate_api_key' not in mapping:
        return mapping
    copied = dict(mapping)
    raw_key = copied.get('title_translate_api_key')
    if isinstance(raw_key, str) and raw_key.strip():
        copied['title_translate_api_key'] = mask_api_key(raw_key)
    return copied


def restore_masked_api_key(incoming: Any, existing: Any) -> None:
    """若提交的 `title_translate_api_key` 为已有 Key 的脱敏掩码，则就地还原为原明文 Key。"""
    if not isinstance(incoming, dict) or not isinstance(existing, dict):
        return
    if 'title_translate_api_key' not in incoming:
        return
    submitted = incoming.get('title_translate_api_key')
    stored = existing.get('title_translate_api_key')
    if is_masked_api_key(submitted, stored):
        incoming['title_translate_api_key'] = stored


def scrub_secret(text: Any, secret: Any) -> str:
    """从日志或错误文案中剥离明文密钥。"""
    msg = '' if text is None else str(text)
    if isinstance(secret, str):
        s = secret.strip()
        if s and s in msg:
            msg = msg.replace(s, mask_api_key(s))
    return msg


def normalize_api_base(api_base: Any, *, strict: bool = False) -> str:
    """规范化并校验 OpenAI 兼容 API Base URL（允许 http/https 及本地/内网地址）。"""
    if not isinstance(api_base, str):
        if strict:
            raise ValueError('API Base URL（title_translate_api_base）必须为字符串')
        return ''
    cleaned = api_base.strip().rstrip('/')
    if not cleaned:
        return ''
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        if strict:
            raise ValueError('API Base URL 包含非法控制字符')
        return ''
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.netloc or not parsed.hostname:
        if strict:
            raise ValueError('API Base URL（title_translate_api_base）必须为合法的 http:// 或 https:// 地址')
        return ''
    return cleaned


def same_api_origin(base_a: Any, base_b: Any) -> bool:
    """判断两个 API Base URL 是否属于同一 origin（scheme + netloc）。"""
    norm_a = normalize_api_base(base_a or '', strict=False)
    norm_b = normalize_api_base(base_b or '', strict=False)
    if not norm_a or not norm_b:
        return False
    pa = urlparse(norm_a)
    pb = urlparse(norm_b)
    return pa.scheme.lower() == pb.scheme.lower() and pa.netloc.lower() == pb.netloc.lower()


def build_chat_completions_url(api_base: str) -> str:
    base = normalize_api_base(api_base, strict=True)
    if not base:
        raise ValueError('API Base URL（title_translate_api_base）不能为空')
    if base.lower().endswith('/chat/completions'):
        return base
    return f'{base}/chat/completions'


def build_models_url(api_base: str) -> str:
    base = normalize_api_base(api_base, strict=True)
    if not base:
        raise ValueError('API Base URL（title_translate_api_base）不能为空')
    lower = base.lower()
    if lower.endswith('/chat/completions'):
        base = base[:-len('/chat/completions')].rstrip('/')
    elif lower.endswith('/models'):
        return base
    return f'{base}/models'


def resolve_translate_config(
    global_cfg: Optional[dict],
    streamer_cfg: Optional[dict] = None,
) -> Dict[str, Any]:
    """合并全局配置与单主播覆写（含 `streamer_cfg['override']`），返回规范化后的运行时翻译配置。"""
    merged: Dict[str, Any] = {}
    if isinstance(global_cfg, dict):
        for key in TITLE_TRANSLATE_CONFIG_KEYS:
            if key in global_cfg and global_cfg[key] is not None:
                merged[key] = global_cfg[key]

    def _apply_layer(layer: Any) -> None:
        if not isinstance(layer, dict):
            return
        for key in TITLE_TRANSLATE_CONFIG_KEYS:
            if key not in layer:
                continue
            val = layer[key]
            if val is None or val == '':
                continue
            merged[key] = val

    _apply_layer(streamer_cfg)
    if isinstance(streamer_cfg, dict) and isinstance(streamer_cfg.get('override'), dict):
        _apply_layer(streamer_cfg.get('override'))

    # 安全隔离：若单主播覆写切换了不同 origin（scheme + netloc）的 api_base 且未自带 api_key，不将全局 api_key 转发至新地址
    global_base = normalize_api_base(
        (global_cfg or {}).get('title_translate_api_base') or '', strict=False
    )
    override_layer = streamer_cfg.get('override') if isinstance(streamer_cfg, dict) else None
    streamer_has_own_key = any(
        isinstance(layer, dict)
        and isinstance(layer.get('title_translate_api_key'), str)
        and layer.get('title_translate_api_key').strip()
        for layer in (streamer_cfg, override_layer)
    )
    resolved_base_raw = normalize_api_base(merged.get('title_translate_api_base') or '', strict=False)
    if (
        not streamer_has_own_key
        and global_base
        and resolved_base_raw
        and not same_api_origin(global_base, resolved_base_raw)
    ):
        merged['title_translate_api_key'] = ''

    enabled = parse_bool_flag(merged.get('title_translate_enabled'), default=False)
    api_base = resolved_base_raw
    raw_key = merged.get('title_translate_api_key')
    api_key = raw_key.strip() if isinstance(raw_key, str) else ''
    raw_model = merged.get('title_translate_model')
    model = raw_model.strip() if isinstance(raw_model, str) else ''

    raw_mode = merged.get('title_translate_mode')
    mode = raw_mode.strip().lower() if isinstance(raw_mode, str) and raw_mode.strip() else DEFAULT_MODE
    if mode not in VALID_MODES:
        mode = DEFAULT_MODE

    raw_prompt = merged.get('title_translate_prompt')
    prompt = raw_prompt.strip() if isinstance(raw_prompt, str) else ''

    raw_timeout = merged.get('title_translate_timeout')
    timeout = DEFAULT_TIMEOUT
    if raw_timeout is not None and raw_timeout != '' and not isinstance(raw_timeout, bool):
        try:
            parsed_timeout = float(raw_timeout)
            if math.isfinite(parsed_timeout) and parsed_timeout > 0:
                timeout = min(MAX_TIMEOUT, max(MIN_TIMEOUT, parsed_timeout))
        except (TypeError, ValueError):
            timeout = DEFAULT_TIMEOUT

    return {
        'enabled': enabled,
        'api_base': api_base,
        'api_key': api_key,
        'model': model,
        'mode': mode,
        'prompt': prompt,
        'timeout': timeout,
    }


def _extract_message_content(resp_json: Any) -> str:
    if not isinstance(resp_json, dict):
        return ''
    choices = resp_json.get('choices')
    if not isinstance(choices, list) or not choices:
        return ''
    first = choices[0]
    if not isinstance(first, dict):
        return ''
    message = first.get('message')
    if not isinstance(message, dict):
        return ''
    content = message.get('content')
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get('text'), str):
                parts.append(item['text'])
        return ' '.join(parts)
    return ''


def clean_translated_title(raw_text: Any, max_chars: int = MAX_BILI_TITLE_LEN) -> str:
    """清理模型输出：去除思考标签、控制字符/换行、首尾引号与多余空白，并执行硬截断。"""
    if not isinstance(raw_text, str):
        return ''
    text = _THINK_BLOCK_RE.sub('', raw_text)
    text = _UNCLOSED_THINK_RE.sub('', text)
    text = _CONTROL_WHITESPACE_RE.sub(' ', text)
    text = _MULTI_SPACE_RE.sub(' ', text).strip()
    # 剥离外层引号（可能多层）
    prev = None
    while text and text != prev:
        prev = text
        text = text.strip(_EDGE_STRIP_CHARS)
    if max_chars > 0 and len(text) > max_chars:
        text = text[:max_chars].strip()
    return text


def _build_headers(api_key: str) -> Dict[str, str]:
    headers = {
        'Content-Type': 'application/json',
        'Accept': 'application/json',
    }
    if api_key:
        headers['Authorization'] = f'Bearer {api_key}'
    return headers


def _extract_http_error_detail(response: httpx.Response, api_key: str) -> str:
    detail = ''
    try:
        body = response.json()
        if isinstance(body, dict):
            err = body.get('error')
            if isinstance(err, dict):
                detail = str(err.get('message') or err.get('code') or '').strip()
            elif isinstance(err, str):
                detail = err.strip()
            elif isinstance(body.get('message'), str):
                detail = body['message'].strip()
    except Exception:
        try:
            detail = response.text.strip()[:200]
        except Exception:
            detail = ''
    detail = scrub_secret(detail, api_key)
    if detail:
        return f'HTTP {response.status_code}: {detail}'
    return f'HTTP {response.status_code}'


def _call_chat_completions(
    source_title: str,
    *,
    api_base: str,
    api_key: str,
    model: str,
    timeout: float,
    max_chars: int,
    custom_prompt: str = '',
) -> str:
    url = build_chat_completions_url(api_base)
    if not model:
        raise ValueError('模型名称（title_translate_model）不能为空')

    system_prompt = custom_prompt.strip() if custom_prompt and custom_prompt.strip() else DEFAULT_SYSTEM_PROMPT
    user_prompt = (
        f'请将以下视频标题翻译/精简为不超过 {max_chars} 个字符的单行中文标题，仅输出最终标题本身：\n'
        f'{source_title}'
    )
    payload = {
        'model': model,
        'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': user_prompt},
        ],
        'temperature': 0.2,
    }
    headers = _build_headers(api_key)

    try:
        with httpx.Client(
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
            max_redirects=3,
            verify=_get_ssl_verify(),
        ) as http_client:
            resp = http_client.post(url, json=payload, headers=headers)
    except Exception as exc:
        raise RuntimeError(scrub_secret(f'请求翻译接口失败: {exc}', api_key)) from exc

    if resp.status_code >= 400:
        raise RuntimeError(_extract_http_error_detail(resp, api_key))

    try:
        data = resp.json()
    except Exception as exc:
        raise RuntimeError(f'翻译接口返回非 JSON 内容: {exc}') from exc

    raw_content = _extract_message_content(data)
    cleaned = clean_translated_title(raw_content, max_chars=max_chars)
    if not cleaned:
        raise RuntimeError('翻译接口返回内容为空')
    return cleaned


def translate_title_cached(
    source_title: str,
    resolved_cfg: Dict[str, Any],
    *,
    max_chars: int = MAX_BILI_TITLE_LEN,
) -> Optional[str]:
    """带进程内 LRU 缓存的标题翻译；失败时记录 WARNING 并返回 None（绝不抛异常阻塞上传）。"""
    api_base = resolved_cfg.get('api_base') or ''
    api_key = resolved_cfg.get('api_key') or ''
    model = resolved_cfg.get('model') or ''
    mode = resolved_cfg.get('mode') or DEFAULT_MODE
    prompt = resolved_cfg.get('prompt') or ''
    timeout = float(resolved_cfg.get('timeout') or DEFAULT_TIMEOUT)

    if not api_base or not model:
        logger.warning('YouTube 标题翻译已开启，但未完整配置 api_base 或 model，跳过翻译并回退原标题')
        return None

    cache_key = (source_title, api_base, model, mode, max_chars, prompt)
    while True:
        with _cache_lock:
            cached = _translation_cache.get(cache_key)
            if cached is not None:
                _translation_cache.move_to_end(cache_key)
                logger.debug('YouTube 标题翻译命中缓存: %r -> %r', source_title, cached)
                return cached
            existing_event = _inflight_events.get(cache_key)
            if existing_event is None:
                leader_event = threading.Event()
                _inflight_events[cache_key] = leader_event
                is_leader = True
            else:
                leader_event = existing_event
                is_leader = False

        if is_leader:
            break

        # 等待同 Key 的首个上游请求完成（限制最大等待时间避免长阻塞）
        finished = leader_event.wait(timeout=timeout)
        cached = _cache_get(cache_key)
        if cached is not None:
            logger.debug('YouTube 标题翻译复用并发结果: %r -> %r', source_title, cached)
            return cached
        if not finished:
            logger.warning('YouTube 标题翻译等待并发请求超时，回退原标题')
            return None
        # 首个请求失败未写入缓存：直接回退原标题，避免同一瞬间惊群打爆失败上游
        return None

    try:
        translated = _call_chat_completions(
            source_title,
            api_base=api_base,
            api_key=api_key,
            model=model,
            timeout=timeout,
            max_chars=max_chars,
            custom_prompt=prompt,
        )
    except Exception as exc:
        safe_err = scrub_secret(str(exc), api_key)
        logger.warning('YouTube 标题翻译失败，回退原标题: %s', safe_err)
        return None
    else:
        _cache_set(cache_key, translated)
        logger.info('YouTube 标题翻译完成 (model=%s): %r -> %r', model, source_title, translated)
        return translated
    finally:
        with _cache_lock:
            if _inflight_events.get(cache_key) is leader_event:
                _inflight_events.pop(cache_key, None)
            leader_event.set()


def inject_original_title_into_description(description: Optional[str], original_title: Optional[str]) -> str:
    """将原始标题前置写入视频简介（若简介已包含该原标题则不重复写入）；超 2000 字时优先缩短前置标题，保留原简介与 @credit 完整。"""
    orig = (original_title or '').strip()
    existing = '' if description is None else str(description)
    if not orig:
        return existing
    if orig in existing:
        return existing
    existing_stripped = existing.strip()
    prefix = '原标题：'
    separator_len = 2 if existing_stripped else 0
    budget = MAX_BILI_DESC_LEN - len(prefix) - separator_len - len(existing_stripped)
    if budget <= 0:
        return existing
    header = f'{prefix}{orig[:budget]}'
    if not existing_stripped:
        return header
    return f'{header}\n\n{existing_stripped}'


def apply_youtube_title_translation(
    *,
    raw_formatted_title: str,
    title_template: str,
    live_title: str,
    stream_url: Any,
    description: Optional[str],
    global_cfg: Optional[dict],
    streamer_cfg: Optional[dict],
    format_fn: Callable[[str], str],
) -> Tuple[str, Optional[str]]:
    """在上传前格式化阶段执行 YouTube 标题翻译与原英文标题回填简介。

    返回 `(final_title, final_description)`；非 YouTube 或未启用时原样返回。
    """
    if not is_youtube_url(stream_url):
        return raw_formatted_title, description

    cfg = resolve_translate_config(global_cfg, streamer_cfg)
    if not cfg['enabled']:
        return raw_formatted_title, description

    has_single_placeholder = (
        isinstance(title_template, str)
        and title_template.count('{title}') == 1
        and isinstance(live_title, str)
        and bool(live_title.strip())
    )

    if has_single_placeholder:
        base_without_title = format_fn('')
        overhead = len(base_without_title)
        if overhead <= MAX_PREFIX_OVERHEAD_FOR_PLACEHOLDER:
            target_scope = 'placeholder'
            source_text = live_title.strip()
            budget = MAX_BILI_TITLE_LEN - overhead
        else:
            target_scope = 'full'
            source_text = raw_formatted_title
            budget = MAX_BILI_TITLE_LEN
    else:
        target_scope = 'full'
        source_text = raw_formatted_title
        budget = MAX_BILI_TITLE_LEN

    is_overflow = len(raw_formatted_title) > MAX_BILI_TITLE_LEN
    if cfg['mode'] == 'always':
        should_translate = is_overflow or is_foreign_title(source_text)
    else:
        should_translate = is_overflow

    if not should_translate:
        return raw_formatted_title, description

    original_ref = (
        live_title.strip()
        if (isinstance(title_template, str) and '{title}' in title_template and isinstance(live_title, str) and live_title.strip())
        else raw_formatted_title
    )

    translated = translate_title_cached(source_text, cfg, max_chars=budget)
    if translated:
        if target_scope == 'placeholder':
            final_title = format_fn(translated)[:MAX_BILI_TITLE_LEN]
        else:
            final_title = translated[:MAX_BILI_TITLE_LEN]

        if translated != source_text or final_title != raw_formatted_title or is_overflow:
            final_desc = inject_original_title_into_description(description, original_ref)
        else:
            final_desc = description
        return final_title, final_desc

    # 翻译失败或未完整配置：静默回退原标题 [:80]；若超长被截断，将完整原标题写入简介兜底
    fallback_title = raw_formatted_title[:MAX_BILI_TITLE_LEN]
    if is_overflow:
        final_desc = inject_original_title_into_description(description, original_ref)
    else:
        final_desc = description
    return fallback_title, final_desc


def fetch_upstream_models(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """调用 OpenAI 兼容协议 `GET <api_base>/models` 拉取上游可用模型列表。"""
    api_base = normalize_api_base(cfg.get('title_translate_api_base') or '', strict=True)
    if not api_base:
        raise ValueError('请先填写 API Base URL（title_translate_api_base）')
    url = build_models_url(api_base)
    raw_key = cfg.get('title_translate_api_key')
    api_key = raw_key.strip() if isinstance(raw_key, str) else ''

    raw_timeout = cfg.get('title_translate_timeout')
    timeout = DEFAULT_TIMEOUT
    if raw_timeout is not None and raw_timeout != '' and not isinstance(raw_timeout, bool):
        try:
            parsed = float(raw_timeout)
            if parsed > 0:
                timeout = min(MAX_TIMEOUT, max(MIN_TIMEOUT, parsed))
        except (TypeError, ValueError):
            pass

    headers = {'Accept': 'application/json'}
    if api_key:
        headers['Authorization'] = f'Bearer {api_key}'

    try:
        with httpx.Client(
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
            max_redirects=3,
            verify=_get_ssl_verify(),
        ) as http_client:
            resp = http_client.get(url, headers=headers)
    except Exception as exc:
        raise RuntimeError(scrub_secret(f'获取上游模型列表失败: {exc}', api_key)) from exc

    if resp.status_code >= 400:
        raise RuntimeError(_extract_http_error_detail(resp, api_key))

    try:
        data = resp.json()
    except Exception as exc:
        raise RuntimeError(f'模型列表接口返回非 JSON 内容: {exc}') from exc

    raw_items = None
    if isinstance(data, dict):
        if isinstance(data.get('data'), list):
            raw_items = data['data']
        elif isinstance(data.get('models'), list):
            raw_items = data['models']
    elif isinstance(data, list):
        raw_items = data

    if raw_items is None:
        raise RuntimeError('上游模型列表响应格式不受支持（缺少 data/models 数组）')

    seen = set()
    models = []
    for item in raw_items:
        model_id = ''
        if isinstance(item, str):
            model_id = item.strip()
        elif isinstance(item, dict):
            raw_id = item.get('id') or item.get('name') or item.get('model')
            if isinstance(raw_id, str):
                model_id = raw_id.strip()
        if model_id and model_id not in seen:
            seen.add(model_id)
            models.append(model_id)

    models.sort(key=lambda s: s.lower())
    return {'ok': True, 'models': models, 'count': len(models)}


def test_title_translate(cfg: Dict[str, Any], sample_title: Optional[str] = None) -> Dict[str, Any]:
    """同步测试标题翻译连通性（绕过开关与缓存），供 WebUI「测试连通性」按钮调用。"""
    api_base = normalize_api_base(cfg.get('title_translate_api_base') or '', strict=True)
    if not api_base:
        raise ValueError('请先填写 API Base URL（title_translate_api_base）')

    raw_model = cfg.get('title_translate_model')
    model = raw_model.strip() if isinstance(raw_model, str) else ''
    if not model:
        raise ValueError('请先填写或选择模型名称（title_translate_model）')

    raw_key = cfg.get('title_translate_api_key')
    api_key = raw_key.strip() if isinstance(raw_key, str) else ''

    raw_prompt = cfg.get('title_translate_prompt')
    custom_prompt = raw_prompt.strip() if isinstance(raw_prompt, str) else ''

    raw_timeout = cfg.get('title_translate_timeout')
    timeout = DEFAULT_TIMEOUT
    if raw_timeout is not None and raw_timeout != '':
        if isinstance(raw_timeout, bool):
            raise ValueError('超时时间（title_translate_timeout）必须为数字')
        try:
            parsed = float(raw_timeout)
            if not math.isfinite(parsed) or parsed < MIN_TIMEOUT or parsed > MAX_TIMEOUT:
                raise ValueError(f'超时时间（title_translate_timeout）必须在 {int(MIN_TIMEOUT)}~{int(MAX_TIMEOUT)} 秒之间')
            timeout = parsed
        except ValueError:
            raise
        except TypeError as exc:
            raise ValueError('超时时间（title_translate_timeout）必须为数字') from exc

    sample = (sample_title or '').strip() or DEFAULT_TEST_SAMPLE_TITLE
    start = time.monotonic()
    translated = _call_chat_completions(
        sample,
        api_base=api_base,
        api_key=api_key,
        model=model,
        timeout=timeout,
        max_chars=MAX_BILI_TITLE_LEN,
        custom_prompt=custom_prompt,
    )
    elapsed_ms = int((time.monotonic() - start) * 1000)
    logger.info('YouTube 标题翻译连通性测试成功 (model=%s, %dms)', model, elapsed_ms)
    return {
        'ok': True,
        'model': model,
        'sample_title': sample,
        'translated_title': translated,
        'elapsed_ms': elapsed_ms,
        'message': f'连通性测试成功（{elapsed_ms}ms）：{translated}',
    }
