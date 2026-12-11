import asyncio
import json

import httpx
from datetime import datetime, timezone
from biliup import inject_system_truststore
from biliup.config import config
import logging

inject_system_truststore()
try:
    import ssl
    import truststore # type: ignore
except ImportError:
    ssl = None
    truststore = None
    _ssl_context = True
else:
    _ssl_context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

DEFAULT_TIMEOUT = httpx.Timeout(
    connect=15.0,
    read=60.0,
    write=60.0,
    pool=15.0,
)
DEFAULT_MAX_RETRIES = 2
DEFAULT_CONNECTION_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=100)
_SAFE_RETRY_METHODS = frozenset({'GET', 'HEAD', 'OPTIONS', 'TRACE'})
logger = logging.getLogger('biliup')


class _RetryingAsyncClient(httpx.AsyncClient):
    async def send(self, request, *args, **kwargs):
        max_retries = max(0, int(DEFAULT_MAX_RETRIES))
        method = str(getattr(request, 'method', 'GET') or 'GET').upper()
        for attempt in range(max_retries + 1):
            try:
                return await super().send(request, *args, **kwargs)
            except (httpx.ConnectTimeout, httpx.ConnectError) as e:
                exc_req = getattr(e, '_request', None)
                redirected = exc_req is not None and exc_req is not request
                if (redirected and method not in _SAFE_RETRY_METHODS) or attempt >= max_retries:
                    raise
                logger.warning(f'HTTP 建连失败 ({method} {request.url})，第 {attempt + 1}/{max_retries} 次重试: {e!r}')
                await asyncio.sleep(0.5 * (attempt + 1))


client = _RetryingAsyncClient(
    http2=True,
    follow_redirects=True,
    timeout=DEFAULT_TIMEOUT,
    limits=DEFAULT_CONNECTION_LIMITS,
    verify=_ssl_context
)
loop = asyncio.get_running_loop()


def check_timerange(name, url=None, fallback_time_range=None):
    try:
        streamers = config.get('streamers') or {}
        streamer_cfg = streamers.get(name)
        if not isinstance(streamer_cfg, dict) and url:
            for candidate in streamers.values():
                if not isinstance(candidate, dict):
                    continue
                cand_url = candidate.get('url')
                if cand_url == url or (isinstance(cand_url, (list, tuple, set)) and url in cand_url):
                    streamer_cfg = candidate
                    break
        if isinstance(streamer_cfg, dict):
            time_range_str = streamer_cfg.get('time_range')
        else:
            time_range_str = fallback_time_range
        if not time_range_str:
            return True
        time_range = json.loads(time_range_str)
        if not isinstance(time_range, (list, tuple)) or len(time_range) != 2:
            return True

        start_dt = datetime.fromisoformat(time_range[0].replace('Z', '+00:00'))
        end_dt = datetime.fromisoformat(time_range[1].replace('Z', '+00:00'))
        if start_dt.tzinfo is not None or end_dt.tzinfo is not None:
            local_tz = datetime.now().astimezone().tzinfo
            if start_dt.tzinfo is None:
                start_dt = start_dt.replace(tzinfo=local_tz)
            if end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=local_tz)
            start = start_dt.astimezone(timezone.utc).time()
            end = end_dt.astimezone(timezone.utc).time()
            now = datetime.now(timezone.utc).time()
        else:
            start = start_dt.time()
            end = end_dt.time()
            now = datetime.now().time()
    except Exception as e:
        logger.error(f'parsing time range {e}')
        return True

    # Normal interval (e.g. 16:00 → 20:00)
    if start <= end:
        return start <= now <= end

    # Cross‑midnight (e.g. 23:00 → 04:00)
    return now >= start or now <= end
