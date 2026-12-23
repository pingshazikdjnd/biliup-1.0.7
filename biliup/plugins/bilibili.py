import time
import json
import re
import asyncio
import threading
from urllib.parse import parse_qsl, urlparse, urlunparse

import httpx

from biliup.common.util import client
from biliup.config import config
from . import match1, logger, wbi
from biliup.Danmaku import DanmakuClient
from ..engine.decorators import Plugin
from ..engine.download import DownloadBase


OFFICIAL_API = "https://api.live.bilibili.com"
STREAM_NAME_REGEXP = r"/live-bvc/\d+/(live_[^/\.]+)"
WBI_WEB_LOCATION = "444.8"
TRANSCODE_QN_WHITELIST = {80, 150, 250, 400, 401}
_BILIUP_PENALTY_STATE = {}  # 新增：全局状态机字典，用于记录各直播间的惩罚等级与拉流时间
_BILIUP_PENALTY_LOCK = threading.Lock()

@Plugin.download(regexp=r'https?://(b23\.tv|live\.bilibili\.com)')
class Bililive(DownloadBase):
    def __init__(self, fname, url, suffix='flv'):
        super().__init__(fname, url, suffix)
        self.live_start_time = 0
        self.bilibili_danmaku = config.get('bilibili_danmaku', False)
        self.bilibili_danmaku_detail = config.get('bilibili_danmaku_detail', False)
        self.bilibili_danmaku_raw = config.get('bilibili_danmaku_raw', False)
        self.__real_room_id = None
        self.__login_mid = 0
        self.__anchor_mid = 0
        user_conf = config.get('user') or {}
        self.bili_cookie = user_conf.get('bili_cookie')
        self.bili_cookie_file = user_conf.get('bili_cookie_file')
        raw_qn = config.get('bili_qn')
        self.bili_qn = int(25000 if raw_qn in (None, '') else raw_qn)
        self.bili_protocol = config.get('bili_protocol') or 'stream'
        self.bili_cdn = config.get('bili_cdn') or []
        hls_timeout = config.get('bili_hls_transcode_timeout', 60)
        self.bili_hls_transcode_timeout = 60 if hls_timeout is None else hls_timeout
        self.bili_liveapi = config.get('bili_liveapi') or OFFICIAL_API
        self.bili_fallback_api = config.get('bili_fallback_api') or OFFICIAL_API
        self._custom_bili_api_list = None
        self.bili_anonymous_origin = config.get('bili_anonymous_origin', False)
        self.bili_cdn_fallback = config.get('bili_cdn_fallback', False)
        self.bili_force_source = bool(config.get('bili_force_source', False))
        self.bili_replace_cn01 = config.get('bili_replace_cn01') or []
        self.bili_wait_transcode = config.get('bili_wait_transcode', False)
        self.bili_transcode_fallback_ffmpeg = config.get('bili_transcode_fallback_ffmpeg', False)
        self._transcode_recheck_count = 0
        self._penalty_rollback_info = None
        try:
            self.bili_wait_transcode_timeout = max(0, int(config.get('bili_wait_transcode_timeout', 120)))
        except (ValueError, TypeError):
            self.bili_wait_transcode_timeout = 120

    def on_non_upstream_abort(self):
        """本地磁盘写满或外部主动停录退出时，经 CAS 校验回滚本次拉流打卡时间戳，避免误算为上游 600s 内断流或覆盖其他会话记录。"""
        info = getattr(self, '_penalty_rollback_info', None)
        if not info:
            return
        self._penalty_rollback_info = None
        if len(info) == 3:
            room_id_str, prev_last_time, written_ts = info
        else:
            room_id_str, prev_last_time = info
            written_ts = None
        with _BILIUP_PENALTY_LOCK:
            state = _BILIUP_PENALTY_STATE.get(room_id_str)
            if isinstance(state, dict):
                if written_ts is None or state.get('last_time') == written_ts:
                    state['last_time'] = prev_last_time

    def _select_target_qn(self, stream_urls: dict):
        """根据期望画质选择实际目标画质键；bili_qn == 0 时选择当前可用的最低画质。"""
        if self.bili_qn in stream_urls:
            return self.bili_qn
        if self.bili_qn == 0:
            return min(stream_urls.keys())
        return next(iter(stream_urls.keys()))

    def _is_quality_degraded(self, stream_urls: dict) -> bool:
        """复用转码画质判定逻辑：检测目标低画质是否未就绪（被迫降级录制原画等其他画质）。"""
        if not stream_urls:
            return False
        if self.bili_qn in TRANSCODE_QN_WHITELIST:
            return self.bili_qn not in stream_urls
        if self.bili_qn == 0:
            return self._select_target_qn(stream_urls) >= 10000
        return False

    @property
    def bili_hls_timeout(self):
        if 'bili_hls_timeout' in self.__dict__:
            val = self.__dict__['bili_hls_timeout']
            return 60 if val is None else val
        return 60 if self.bili_hls_transcode_timeout is None else self.bili_hls_transcode_timeout

    @bili_hls_timeout.setter
    def bili_hls_timeout(self, value):
        self.bili_hls_transcode_timeout = value
        self.__dict__.pop('bili_hls_timeout', None)

    @property
    def bili_api_list(self):
        if 'bili_api_list' in self.__dict__ and self.__dict__['bili_api_list'] is not None:
            return list(dict.fromkeys(self.__dict__['bili_api_list']))
        if self._custom_bili_api_list is not None:
            return list(dict.fromkeys(self._custom_bili_api_list))
        return list(dict.fromkeys([
            normalize_url(self.bili_liveapi or OFFICIAL_API).rstrip('/'),
            normalize_url(self.bili_fallback_api or OFFICIAL_API).rstrip('/'),
        ]))

    @bili_api_list.setter
    def bili_api_list(self, value):
        self._custom_bili_api_list = None if value is None else list(value)
        self.__dict__.pop('bili_api_list', None)

    async def acheck_stream(self, is_check=False):
        self._prefer_ffmpeg_for_segment_recheck = False
        self._retryable_failure = False
        try:
            self.bili_qn = int(25000 if self.bili_qn in (None, '') else self.bili_qn)
        except (ValueError, TypeError):
            self.bili_qn = 25000
        try:
            self.bili_wait_transcode_timeout = max(0, int(self.bili_wait_transcode_timeout))
        except (ValueError, TypeError):
            self.bili_wait_transcode_timeout = 120

        if "b23.tv" in self.url:
            try:
                resp = await client.get(self.url, follow_redirects=False)
                if resp.status_code in {429, 500, 502, 503, 504}:
                    logger.warning(f"{self.plugin_msg}: 短链解析返回瞬态状态码 {resp.status_code}，等待重试")
                    self._retryable_failure = True
                    return False
                if resp.status_code not in {301, 302}:
                    raise Exception("不支持的链接")
                url = str(resp.next_request.url)
                if "live.bilibili" not in url:
                    raise Exception("不支持的链接")
                self.url = url
            except (httpx.TimeoutException, httpx.NetworkError, TimeoutError, ConnectionError) as e:
                logger.error(f"{self.plugin_msg}: {e}")
                self._retryable_failure = True
                return False
            except Exception as e:
                logger.error(f"{self.plugin_msg}: {e}")
                return False

        room_id: str = match1(self.url, r'bilibili.com/(\d+)')
        if self.bili_cookie:
            self.fake_headers['cookie'] = self.bili_cookie
        if self.bili_cookie_file:
            try:
                with open(self.bili_cookie_file, encoding='utf-8') as stream:
                    cookies = json.load(stream)["cookie_info"]["cookies"]
                    cookies_str = ''
                    for i in cookies:
                        cookies_str += f"{i['name']}={i['value']};"
                    self.fake_headers['cookie'] = cookies_str
            except Exception:
                logger.exception("load_cookies error")
        self.fake_headers['referer'] = self.url

        if wbi.key is None or int(time.time()) - wbi.last_update >= wbi.UPDATE_INTERVAL:
            await self.update_wbi()

        if wbi.key is None:
            logger.warning(f"{self.plugin_msg}: WBI key 未就绪，等待下次重试")
            self._retryable_failure = True
            return False

        # 获取直播状态与房间标题
        try:
            params = {
                "room_id": room_id,
                "web_location": WBI_WEB_LOCATION,
            }
            wbi.sign(params)
            room_info = await client.get(
                f"{OFFICIAL_API}/xlive/web-room/v1/index/getInfoByRoom",
                params=params,
                headers=self.fake_headers)
            room_info.raise_for_status()
            room_info = room_info.json()
        except httpx.HTTPStatusError as e:
            logger.error(f"{self.plugin_msg}: {e}", exc_info=True)
            if e.response is not None and e.response.status_code in {429, 500, 502, 503, 504}:
                self._retryable_failure = True
            return False
        except (httpx.TimeoutException, httpx.NetworkError, TimeoutError, ConnectionError) as e:
            logger.error(f"{self.plugin_msg}: {e}", exc_info=True)
            self._retryable_failure = True
            return False
        except Exception as e:
            logger.error(f"{self.plugin_msg}: {e}", exc_info=True)
            return False
        if not isinstance(room_info, dict) or room_info.get('code') != 0:
            logger.error(f"{self.plugin_msg}: {room_info}")
            return False
        data = room_info.get('data')
        room_data = data.get('room_info') if isinstance(data, dict) else None
        if not isinstance(room_data, dict) or room_data.get('live_status') is None:
            logger.error(f"{self.plugin_msg}: getInfoByRoom 返回异常数据结构: {room_info}")
            self._retryable_failure = True
            return False
        if room_data.get('live_status') != 1:
            logger.debug(f"{self.plugin_msg}: 未开播")
            self._retryable_failure = False
            self.raw_stream_url = None
            return False

        self.live_cover_url = room_data.get('cover')
        self.room_title = room_data.get('title')
        self.__real_room_id = room_data.get('room_id')
        self.__anchor_mid = room_data.get('uid')
        raw_live_start_time = room_data.get('live_start_time')
        live_start_time = 0 if raw_live_start_time is None else raw_live_start_time
        special_type = room_data.get('special_type', 0)  # 0: 公开直播, 1: 付费直播, 199: 纯净页面
        is_new_live = live_start_time > self.live_start_time

        if is_check:
            return True
        else:
            self.__login_mid = await self.check_login_status()
            self._penalty_rollback_info = None

        # 复用原画 m3u8 流
        if  self.raw_stream_url is not None \
            and ".m3u8" in self.raw_stream_url \
            and self.bili_qn >= 10000 \
            and not is_new_live:
            url = await self.acheck_url_healthy(self.raw_stream_url)
            if url is not None:
                logger.debug(f"{self.plugin_msg}: 复用 {url}")
                self.raw_stream_url = url
                room_id_str = str(self.__real_room_id)
                with _BILIUP_PENALTY_LOCK:
                    state = _BILIUP_PENALTY_STATE.setdefault(room_id_str, {'level': 0, 'last_time': 0})
                    prev_last_time = state.get('last_time', 0)
                    written_ts = time.time()
                    state['last_time'] = written_ts
                self._penalty_rollback_info = (room_id_str, prev_last_time, written_ts)
                self.live_start_time = live_start_time
                self._transcode_recheck_count = 0
                return True
            else:
                self.raw_stream_url = None

        # ================= 新增：状态机分级惩罚与600秒自愈窗口判定 =================
        room_id_str = str(self.__real_room_id)
        with _BILIUP_PENALTY_LOCK:
            state = _BILIUP_PENALTY_STATE.setdefault(room_id_str, {'level': 0, 'last_time': 0})
            if not getattr(self, '_skip_penalty_update', False):
                current_time = time.time()
                last_time = state['last_time']

                if last_time > 0:
                    heal_window = 600
                    if isinstance(self.segment_time, str) and ':' in self.segment_time:
                        try:
                            h, m, s = map(int, self.segment_time.strip().split(':'))
                            seg_sec = h * 3600 + m * 60 + s
                            if 0 < seg_sec < heal_window:
                                heal_window = max(60, seg_sec - 30)
                        except (ValueError, TypeError):
                            pass
                    last_eff = getattr(self, '_last_effective_segment_sec', None)
                    if isinstance(last_eff, int) and not isinstance(last_eff, bool) and 0 < last_eff < heal_window:
                        heal_window = max(60, last_eff - 30)
                    if (current_time - last_time) >= heal_window:
                        if state['level'] != 0:
                            logger.info(f"{self.plugin_msg}: 录制已稳定超过自愈窗口({heal_window}s)，网络自愈，惩罚等级重置为 Level 0 (正常模式)")
                        state['level'] = 0
                    else:
                        if state['level'] == 0:
                            state['level'] = 1
                            logger.warning(f"{self.plugin_msg}: 距离上次拉流不足{heal_window}秒即断开！升级至 Level 1 惩罚期，优先使用回退 API。")
                        elif state['level'] == 1:
                            state['level'] = 2
                            logger.warning(f"{self.plugin_msg}: 连回退 API 也出现快速断流！升级至 Level 2 探测期，强制换回官方 API 以打破死锁。")
                        elif state['level'] == 2:
                            state['level'] = 0
                            logger.warning(f"{self.plugin_msg}: 探测期依然快速断流，重置惩罚等级回 Level 0 重新循环。")
        # =========================================================================

        # --- 等待转码流逻辑 (替换原第 154 行) ---
        start_wait_time = time.time()
        empty_retry_count = 0

        while True:
            stream_urls = await self.aget_stream(self.bili_qn, self.bili_protocol, special_type)

            # 1. 空流处理：仅在等待转码功能开启时做有限重试，否则直接break交给原有逻辑
            if not stream_urls:
                if self.bili_wait_transcode and is_new_live:
                    empty_retry_count += 1
                    if empty_retry_count <= 3 and (time.time() - start_wait_time) < self.bili_wait_transcode_timeout:
                        logger.warning(f"{self.plugin_msg}: 获取流为空 (可能网络抖动)，将在 15 秒后重试 ({empty_retry_count}/3)...")
                        await asyncio.sleep(15)
                        continue
                break  # 功能关闭或重试耗尽，交给原有 155-165 行处理

            # 2. 正常流：重置抖动计数器
            empty_retry_count = 0

            # 3. 等待转码判定（复用 _is_quality_degraded 判定）
            if (self.bili_wait_transcode
                    and is_new_live
                    and self._is_quality_degraded(stream_urls)):

                elapsed = time.time() - start_wait_time
                if elapsed < self.bili_wait_transcode_timeout:
                    logger.warning(
                        f"{self.plugin_msg}: 期望转码画质 {self.bili_qn} 暂未生成 (转码中)，已等待 {int(elapsed)}秒，"
                        f"将在 15 秒后重试..."
                    )
                    await asyncio.sleep(15)
                    continue
                else:
                    logger.warning(
                        f"{self.plugin_msg}: 等待转码画质 {self.bili_qn} 超时 ({self.bili_wait_transcode_timeout}秒)，"
                        f"将直接以当前可用最高画质开始录制。"
                    )
            break
        # --- 等待转码流逻辑结束 ---
        effective_protocol = self.bili_protocol
        if not stream_urls:
            if self.bili_protocol == 'hls_fmp4':
                try:
                    hls_timeout = int(self.bili_hls_timeout)
                except (ValueError, TypeError):
                    hls_timeout = 60
                if int(time.time()) - live_start_time <= hls_timeout:
                    logger.warning(f"{self.plugin_msg}: 暂未提供 hls_fmp4 流，等待下一次检测")
                    self._retryable_failure = True
                    return False
                else:
                    # 回退首个可用格式
                    effective_protocol = 'stream'
                    stream_urls = await self.aget_stream(self.bili_qn, 'stream', special_type)
                    if not stream_urls:
                        logger.error(f"{self.plugin_msg}: hls_fmp4 回退获取 stream 流失败")
                        self._retryable_failure = True
                        return False
            else:
                logger.error(f"{self.plugin_msg}: 获取{self.bili_protocol}流失败")
                self._retryable_failure = True
                return False

        selected_qn = self._select_target_qn(stream_urls)
        target_quality_stream = stream_urls[selected_qn]

        ordered_candidates = []
        seen_cdns = set()
        if self.bili_cdn is not None:
            for cdn in self.bili_cdn:
                if cdn in seen_cdns:
                    continue
                stream_info = target_quality_stream.get(cdn)
                if stream_info is not None:
                    seen_cdns.add(cdn)
                    ordered_candidates.append((cdn, stream_info))
        for cdn, stream_info in target_quality_stream.items():
            if cdn not in seen_cdns:
                seen_cdns.add(cdn)
                ordered_candidates.append((cdn, stream_info))

        if not ordered_candidates:
            logger.error(f"{self.plugin_msg}: 获取{self.bili_protocol}流候选节点为空")
            self.raw_stream_url = None
            self._retryable_failure = True
            return False

        # 回退与原画选流改写（cn-gotcha01 替换 / 强制真原画）
        if self.bili_cdn_fallback:
            for idx, (cdn, stream_info) in enumerate(ordered_candidates):
                stream_url = stream_info['url']
                candidate_url = f"{stream_url['host']}{stream_url['base_url']}{stream_url['extra']}"
                try:
                    rewritten_url, verified = await self._apply_origin_stream_rewrites(
                        cdn, candidate_url, selected_qn, effective_protocol=effective_protocol
                    )
                    healthy_url = rewritten_url if verified else await self.acheck_url_healthy(rewritten_url)
                    if healthy_url is not None:
                        self.raw_stream_url = healthy_url
                        if idx > 0:
                            logger.info(f"{self.plugin_msg}: cdn_fallback 回退到 {cdn} - {rewritten_url}")
                        else:
                            logger.debug(f"{self.plugin_msg}: 使用 {cdn} 流")
                        break
                except Exception as e:
                    logger.error(f"{self.plugin_msg}: cdn_fallback {e} - {candidate_url}")
                    continue
            else:
                logger.error(f"{self.plugin_msg}: 所有 cdn 均不可用")
                self.raw_stream_url = None
                self._retryable_failure = True
                return False
        else:
            current_cdn, stream_info = ordered_candidates[0]
            stream_url = stream_info['url']
            logger.debug(f"{self.plugin_msg}: 使用 {current_cdn} 流")
            active_url = f"{stream_url['host']}{stream_url['base_url']}{stream_url['extra']}"
            self.raw_stream_url, _ = await self._apply_origin_stream_rewrites(
                current_cdn, active_url, selected_qn, effective_protocol=effective_protocol
            )

        if (bool(self.bili_transcode_fallback_ffmpeg)
                and self.downloader in ('mesio', 'stream-gears')
                and self._is_quality_degraded(stream_urls)):
            self._prefer_ffmpeg_for_segment_recheck = True
            self._transcode_recheck_count += 1
            logger.warning(
                f"{self.plugin_msg}: 未获取到目标转码画质 {self.bili_qn}（当前实际画质 {selected_qn}），"
                f"本段将优先回退 ffmpeg 录制，待分段结束后重新检测画质并切回 {self.downloader}。"
            )
        else:
            self._transcode_recheck_count = 0

        # ================= 新增：成功拉流全局打卡更新时间戳 =================
        with _BILIUP_PENALTY_LOCK:
            state = _BILIUP_PENALTY_STATE.setdefault(room_id_str, {'level': 0, 'last_time': 0})
            prev_last_time = state.get('last_time', 0)
            written_ts = time.time()
            state['last_time'] = written_ts
        self._penalty_rollback_info = (room_id_str, prev_last_time, written_ts)
        self.live_start_time = live_start_time
        # ====================================================================

        return True

    async def _apply_origin_stream_rewrites(self, cdn: str, active_url: str, selected_qn: int, effective_protocol=None):
        """按配置契约依次应用 cn-gotcha01 节点替换与强制真原画（仅限 TS/FMP4 的 cn-gotcha01，且 qn >= 10000）。"""
        verified_healthy = None
        original_url = active_url
        protocol = effective_protocol if effective_protocol is not None else self.bili_protocol
        is_cn01 = 'cn-gotcha01' in (cdn or '') or 'cn-gotcha01' in original_url

        if self.bili_replace_cn01 and is_cn01:
            for sid in _expand_cn01_replacements(self.bili_replace_cn01):
                replaced = _replace_cn01_stream_url(active_url, sid)
                if not replaced:
                    continue
                healthy = await self.acheck_url_healthy(replaced)
                if healthy is not None:
                    active_url = replaced
                    verified_healthy = healthy
                    break

        if (
            self.bili_force_source
            and protocol in ('hls_ts', 'hls_fmp4')
            and is_cn01
            and selected_qn >= 10000
            and selected_qn != 20000
        ):
            forced = _rewrite_force_source_url(active_url)
            if forced:
                healthy = await self.acheck_url_healthy(forced)
                if healthy is not None:
                    return healthy, True

        if verified_healthy is not None:
            return verified_healthy, True
        return active_url, False

    def danmaku_init(self):
        if self.bilibili_danmaku:
            self.danmaku = DanmakuClient(
                self.url, self.gen_download_filename(), {
                    'room_id': self.__real_room_id,
                    'cookie': self.fake_headers.get('cookie', ''),
                    'detail': self.bilibili_danmaku_detail,
                    'raw': self.bilibili_danmaku_raw,
                    'uid': self.__login_mid
                }
            )

    def update_headers(self, headers: dict):
        # 拉流与健康检查共用 stream_headers，只补充防盗链 referer，不复制 cookie
        headers['referer'] = self.url or 'https://live.bilibili.com/'

    async def get_play_info(self, api: str, qn: int = 10000) -> dict:
        full_url = f"{api}/xlive/web-room/v2/index/getRoomPlayInfo"
        try:
            params = {
                'room_id': str(self.__real_room_id),
                # 'no_playurl': '0',
                # 'mask': '1',
                'qn': str(qn),
                'platform': 'html5',  # 平台名称，web, html5, android, ios
                'protocol': '0,1',  # 流协议，0: http_stream(flv), 1: http_hls
                'format': '0,1,2',  # 编码格式，0: flv, 1: ts, 2: fmp4
                'codec': '0',  # 编码器，0: avc, 1: hevc, 2: av1
                # 'ptype': '8', # P2P配置，-1: disable, 8: WebRTC, 8192: MisakaTunnel
                'dolby': '5', # 杜比格式，5: 杜比音频
                # 'panorama': '1', # 全景(不支持 html5)
                # 'hdr_type': '0,1', # HDR类型(不支持 html5)，0: SDR, 1: PQ
                # 'req_reason': '0', # 请求原因，0: Normal, 1: PlayError
                # 'http': '1', # 优先 http 协议
                'web_location': WBI_WEB_LOCATION,
            }
            wbi.sign(params)
            api_res = await client.get(
                full_url, params=params, headers=self.fake_headers
            )
            api_res = json.loads(api_res.text)
            if api_res['code'] != 0:
                logger.error(f"{self.plugin_msg}: {api} 返回内容错误: {api_res}")
                return {}
            return api_res['data']
        except json.JSONDecodeError:
            logger.error(f"{self.plugin_msg}: {api} 返回内容错误: {api_res.text}")
        except Exception as e:
            logger.error(f"{self.plugin_msg}: {api} 获取 play_info 失败 -> {e}", exc_info=True)
        return {}

    async def get_master_m3u8(self, api: str) -> dict:
        full_url = f"{api}/xlive/play-gateway/master/url"
        params = {
            "cid": self.__real_room_id,
            "mid": self.__login_mid or self.__anchor_mid,
            "pt": "web", # platform
            "p2p_type": "-1",
            "net": 0,
            "free_type": 0,
            "build": 0,
            "feature": 2,
            "qn": self.bili_qn,
            "drm_type": 0,
            "codec": "0,1",
        }
        try:
            m3u8_res = await client.get(
                full_url, params=params, headers=self.fake_headers
            )
            if m3u8_res.status_code == 200 and m3u8_res.text.startswith("#EXTM3U"):
                return self.parse_master_m3u8(m3u8_res.text)
        except Exception as e:
            logger.error(f"{self.plugin_msg}: {api} 获取 m3u8 失败 -> {e}", exc_info=True)
        return {}

    async def aget_stream(self, qn: int = 10000, protocol: str = 'stream', special_type: int = 0) -> dict:
        """
        :param qn: 目标画质
        :param protocol: 流协议
        :param special_type: 特殊直播类型
        :return: 流信息
        """
        stream_urls = {}

        # ================= 新增：根据状态机分级动态编排 API 路由优先级 =================
        room_id_str = str(self.__real_room_id)
        level = _BILIUP_PENALTY_STATE.get(room_id_str, {}).get('level', 0)
        
        api_list = list(self.bili_api_list)
        if level == 1:
            api_list.reverse()
            logger.info(f"{self.plugin_msg}: 处于 Level 1 惩罚期，优先编排回退 API 链路")
        elif level == 2:
            logger.info(f"{self.plugin_msg}: 处于 Level 2 探测期，强行激活官方 API 重新探测")
        # =============================================================================

        if protocol == 'hls_fmp4':
            target_protocol, target_format = 'http_hls', 'fmp4'
        elif protocol == 'hls_ts':
            target_protocol, target_format = 'http_hls', 'ts'
        else:
            target_protocol, target_format = 'http_stream', 'flv'

        for api in api_list:  # 修改：遍历重排后的 api_list
            play_info = await self.get_play_info(api, qn)
            if not play_info or check_areablock(play_info):
                # logger.error(f"{self.plugin_msg}: {api} 返回内容错误: {play_info}")
                continue
            streams = (play_info.get('playurl_info') or {}).get('playurl', {}).get('stream') or []
            if protocol == 'hls_fmp4' and self.bili_anonymous_origin:
                if special_type in play_info.get('all_special_types', []) and not self.__login_mid:
                    logger.warning(f"{self.plugin_msg}: 特殊直播{special_type}")
                else:
                    stream_urls = await self.get_master_m3u8(api)
                    if stream_urls:
                        break
            if not streams:
                continue
            for stream in streams:
                if stream.get('protocol_name') != target_protocol:
                    continue
                for fmt in stream.get('format') or []:
                    if fmt.get('format_name') != target_format:
                        continue
                    merged_streams = {}
                    for codec_item in fmt.get('codec') or []:
                        if not isinstance(codec_item, dict):
                            continue
                        parsed = self.parse_stream_url(codec_item)
                        if not parsed:
                            continue
                        for parsed_qn, cdn_map in parsed.items():
                            target_cdns = merged_streams.setdefault(parsed_qn, {})
                            existing_unnamed_urls = {
                                (
                                    item['url']['host'],
                                    item['url']['base_url'],
                                    item['url']['extra'],
                                )
                                for key, item in target_cdns.items()
                                if key.startswith('cdn_')
                            }
                            for cdn_name, cdn_info in cdn_map.items():
                                extra = cdn_info.get('url', {}).get('extra', '')
                                if match1(extra, r'cdn=([^&]+)'):
                                    target_cdns.setdefault(cdn_name, cdn_info)
                                else:
                                    endpoint = (
                                        cdn_info['url']['host'],
                                        cdn_info['url']['base_url'],
                                        extra,
                                    )
                                    if endpoint in existing_unnamed_urls:
                                        continue
                                    dedup_key = cdn_name
                                    suffix_idx = 0
                                    while dedup_key in target_cdns:
                                        suffix_idx += 1
                                        dedup_key = f'cdn_{suffix_idx}'
                                    target_cdns[dedup_key] = cdn_info
                                    existing_unnamed_urls.add(endpoint)
                    # fmp4 可能没有原画
                    if protocol == 'hls_fmp4' and qn in {10000, 25000} and qn not in merged_streams:
                        continue
                    if merged_streams:
                        stream_urls = merged_streams
                        break
                if stream_urls:
                    break
            if stream_urls:
                break
        # 空字典照常返回，重试交给上层方法处理
        return stream_urls

    async def get_user_status(self) -> dict:
        try:
            nav_res = await client.get(
                'https://api.bilibili.com/x/web-interface/nav',
                headers=self.fake_headers
            )
            nav_res.raise_for_status()
            nav_res = json.loads(nav_res.text)
            if (
                nav_res['code'] == 0 or
                (nav_res['code'] == -101 and nav_res['message'] == '账号未登录')
            ):
                return nav_res['data']
            logger.error(f"{self.plugin_msg}: 获取 nav 失败-{nav_res}")
        except:
            logger.error(f"{self.plugin_msg}: 获取 nav 失败", exc_info=True)
        return {}

    async def update_wbi(self):
        def _extract_key(url):
            if not url:
                return None
            slash = url.rfind('/')
            dot = url.find('.', slash)
            if slash == -1 or dot == -1:
                return None
            return url[slash + 1:dot]
        data = await self.get_user_status()
        wbi_key = data.get('wbi_img')
        if wbi_key:
            img_key = _extract_key(wbi_key.get('img_url'))
            sub_key = _extract_key(wbi_key.get('sub_url'))
            if img_key and sub_key:
                wbi.update_key(img_key, sub_key)
            else:
                logger.warning(f"img_key-{img_key}, sub_key-{sub_key}")
        else:
            logger.warning(f"Can not get wbi key by {data}")

    async def check_login_status(self) -> int:
        """
        检查B站登录状态
        :return: 当前登录用户 mid
        """
        try:
            data = await self.get_user_status()
            if data.get('isLogin'):
                logger.info(f"用户名：{data['uname']}, mid: {data['mid']}")
                return data['mid']
            else:
                logger.warning(f"{self.plugin_msg}: 未登录，或将只能录制到最低画质。")
        except Exception as e:
            logger.error(f"{self.plugin_msg}: 登录态校验失败 {e}")
        return 0

    def parse_stream_url(self, *args) -> dict:
        suffix_regexp = r'suffix=([^&]+)'
        if isinstance(args[0], str):
            url = args[0]
            parsed = urlparse(url)
            scheme = parsed.scheme or 'https'
            host = f"{scheme}://{parsed.netloc}" if parsed.netloc else ''
            base_url = f"{parsed.path}?" if parsed.query else parsed.path
            stream_url = {
                'host': host,
                'base_url': base_url,
                'extra': parsed.query,
            }
            return {
                'url': stream_url,
                'stream_name': match1(url, STREAM_NAME_REGEXP),
                'suffix': match1(url, suffix_regexp)
            }
        elif isinstance(args[0], dict):
            streams = {}
            current_qn = args[0].get('current_qn')
            base_url = args[0].get('base_url')
            if current_qn is None or not base_url:
                return streams
            cdn_map = {}
            for idx, info in enumerate(args[0].get('url_info') or []):
                if not isinstance(info, dict):
                    continue
                host = info.get('host')
                if not host:
                    continue
                extra = info.get('extra') or ''
                cdn_name = match1(extra, r'cdn=([^&]+)') or f'cdn_{idx}'
                stream_url = {
                    'host': host,
                    'base_url': base_url,
                    'extra': extra
                }
                cdn_map.setdefault(cdn_name, {
                    'url': stream_url,
                    'stream_name': match1(base_url, STREAM_NAME_REGEXP),
                    'suffix': match1(extra, suffix_regexp)
                })
            if cdn_map:
                streams[current_qn] = cdn_map
            return streams


    def parse_master_m3u8(self, m3u8_content: str) -> dict:
        """
        Returns:
            {
                "qn值": {
                    "cdn名称": {
                        "url": parsed_stream_url,
                        "stream_name": "流名称",
                        "suffix": "二压后缀"
                    }
                }
            }
        """
        lines = m3u8_content.strip().splitlines()
        current_qn = None
        result = {}

        if not lines or not lines[0].startswith('#EXTM3U'):
            raise ValueError('Invalid m3u8 file')

        for line in lines:
            if line.startswith('#EXT-X-STREAM-INF:'):
                codec = match1(line, r'CODECS="([^"]+)"')
                qn_str = match1(line, r'BILI-QN=(\d+)')
                current_qn = int(qn_str) if qn_str else None

                if codec and current_qn is not None:
                    if 'avc' in codec.lower():
                        result.setdefault(current_qn, {})
                    else:
                        current_qn = None
                else:
                    current_qn = None

            elif line.startswith('http') and current_qn is not None:
                cdn_name = match1(line, r'cdn=([^&]+)')
                if cdn_name:
                    result[current_qn].setdefault(cdn_name, self.parse_stream_url(line))

        filtered = {k: v for k, v in result.items() if v}
        return dict(sorted(filtered.items(), key=lambda x: int(x[0]), reverse=True))

# Copy from room-player.js
def check_areablock(data):
    '''
    :return: True if area block
    '''
    playurl_info = data.get('playurl_info') if isinstance(data, dict) else None
    if not isinstance(playurl_info, dict) or not playurl_info.get('playurl'):
        logger.error('Sorry, bilibili is currently not available in your country according to copyright restrictions.')
        logger.error('非常抱歉，根据版权方要求，您所在的地区无法观看本直播')
        return True
    return False

def normalize_url(url: str) -> str:
    return url if url.startswith(('http://', 'https://')) else 'http://' + url


def _expand_cn01_replacements(entries) -> list:
    if isinstance(entries, str):
        entries = [entries]
    result = []
    for entry in entries or []:
        if not isinstance(entry, str):
            continue
        for item in entry.split(','):
            cleaned = item.strip().rstrip('/')
            if cleaned:
                result.append(cleaned)
    return result


def _replace_cn01_stream_url(stream_url: str, replacement: str):
    try:
        parsed = urlparse(stream_url)
    except ValueError:
        return None
    if not parsed.scheme or not parsed.netloc:
        return None
    try:
        if replacement.startswith(('http://', 'https://')):
            target = urlparse(replacement)
        elif '.' in replacement or ':' in replacement:
            target = urlparse(f"{parsed.scheme}://{replacement}")
        else:
            target = urlparse(f"https://{replacement}.bilivideo.com")
    except ValueError:
        return None
    if not target.netloc:
        return None
    return urlunparse((
        target.scheme or parsed.scheme,
        target.netloc,
        parsed.path,
        parsed.params,
        parsed.query,
        parsed.fragment,
    ))


def _strip_stream_quality_suffix(base_url: str, explicit_suffix=None):
    segments = base_url.split('/')
    stream_idx = next((i for i, seg in enumerate(segments) if seg.startswith('live_')), None)
    if stream_idx is None:
        return None
    seg = segments[stream_idx]
    if '.' in seg:
        stem, ext = seg.split('.', 1)
    else:
        stem, ext = seg, None

    if explicit_suffix:
        suffix_to_strip = explicit_suffix
    else:
        parts = stem.split('_')
        if len(parts) < 4:
            return None
        tag = parts[-1]
        if not tag or tag.isdigit() or tag.lower() in {'origin', 'uhd', 'maxhevc'}:
            return None
        suffix_to_strip = tag

    needle = f"_{suffix_to_strip}"
    if stem.endswith(needle):
        stripped_stem = stem[:-len(needle)]
    elif needle in stem:
        stripped_stem = stem.replace(needle, '', 1)
    else:
        return None
    if stripped_stem == stem:
        return None

    segments[stream_idx] = f"{stripped_stem}.{ext}" if ext is not None else stripped_stem
    return '/'.join(segments)


def _truncate_sk_query_param(query: str) -> str:
    pairs = []
    for pair in query.split('&'):
        if '=' in pair:
            k, v = pair.split('=', 1)
            if k == 'sk' and len(v) > 32:
                pairs.append(f"sk={v[:32]}")
                continue
        pairs.append(pair)
    return '&'.join(pairs)


def _rewrite_force_source_url(stream_url: str):
    if '#' in stream_url:
        before_fragment, fragment = stream_url.split('#', 1)
    else:
        before_fragment, fragment = stream_url, None
    if '?' in before_fragment:
        base_part, query_part = before_fragment.split('?', 1)
    else:
        base_part, query_part = before_fragment, None

    query_suffix = None
    if query_part:
        for k, v in parse_qsl(query_part, keep_blank_values=True):
            if k == 'suffix' and v.strip():
                query_suffix = v.strip()
                break
    if query_suffix and query_suffix.lower() in {'origin', 'uhd', 'maxhevc'}:
        return None

    new_base = _strip_stream_quality_suffix(base_part, query_suffix)
    if not new_base:
        return None
    new_query = _truncate_sk_query_param(query_part) if query_part is not None else None

    out = new_base
    if new_query is not None:
        out += f"?{new_query}"
    if fragment is not None:
        out += f"#{fragment}"
    return out
