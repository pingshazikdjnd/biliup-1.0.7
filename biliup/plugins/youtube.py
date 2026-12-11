import asyncio
import copy
import json
import os
import shutil
import subprocess
import threading
from typing import Optional
from urllib.parse import urlparse

from biliup.common.youtube_tools import build_youtube_ydl_opts, get_yt_dlp, track_yt_dlp_job
from biliup.config import config
from ..engine.decorators import Plugin
from . import logger
from ..engine.download import DownloadBase, MIN_VALID_MEDIA_BYTES, _build_pdeathsig_preexec_fn, _is_disk_full_error

yt_dlp = get_yt_dlp()


def _resolve_yt_dlp():
    global yt_dlp
    latest = get_yt_dlp()
    if latest is not yt_dlp and getattr(yt_dlp, '__name__', None) == 'yt_dlp':
        yt_dlp = latest
    return yt_dlp

VALID_URL_BASE = r'https?://(?:(?:www|m)\.)?youtube\.com/(?P<id>(?!.*?/live$).*?)\??(.*?)'
VALID_URL_LIVE = r'https?://(?:(?:www|m)\.)?youtube\.com/(?P<id>.*?)/live'

# proxy = "http://127.0.0.1:7890"
proxy = None


def _is_valid_http_url(value) -> bool:
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if not stripped:
        return False
    parsed = urlparse(stripped)
    return parsed.scheme.lower() in ('http', 'https') and bool(parsed.netloc)


def _is_hls_candidate(url_lower: str, proto: str = '') -> bool:
    return 'm3u8' in proto or 'hls' in proto or '.m3u8' in url_lower


def _is_flv_candidate(url_lower: str, proto: str = '', ext: str = '') -> bool:
    return ext == 'flv' or 'flv' in proto or '.flv' in url_lower


def _is_dash_candidate(url_lower: str, proto: str = '') -> bool:
    return 'dash' in proto or 'mpd' in proto or '.mpd' in url_lower


def _extract_live_stream_url(info: dict, *, hls_only: bool = False) -> Optional[str]:
    """防御性提取直播流地址，优先 HLS/FLV，避免将 DASH .mpd 喂给 stream-gears。"""
    if not isinstance(info, dict):
        return None
    dash_manifest = None
    top_manifest = info.get('manifest_url')
    if _is_valid_http_url(top_manifest):
        top_clean = top_manifest.strip()
        top_lower = top_clean.lower()
        top_proto = str(info.get('protocol') or '').lower()
        if _is_dash_candidate(top_lower, top_proto):
            dash_manifest = top_clean
        else:
            return top_clean

    other_manifest = None
    hls_url = None
    flv_url = None
    video_url = None
    fallback_url = None

    for key in ('requested_formats', 'formats'):
        fmt_list = info.get(key)
        if not isinstance(fmt_list, (list, tuple)):
            continue
        for fmt in fmt_list:
            if not isinstance(fmt, dict):
                continue
            proto = str(fmt.get('protocol') or '').lower()
            ext = str(fmt.get('ext') or '').lower()
            if proto == 'mhtml' or ext == 'mhtml':
                continue

            m_url = fmt.get('manifest_url')
            if _is_valid_http_url(m_url):
                m_clean = m_url.strip()
                m_lower = m_clean.lower()
                if _is_hls_candidate(m_lower, proto):
                    return m_clean
                if _is_dash_candidate(m_lower, proto):
                    if dash_manifest is None:
                        dash_manifest = m_clean
                elif other_manifest is None:
                    other_manifest = m_clean

            f_url = fmt.get('url')
            if _is_valid_http_url(f_url):
                f_clean = f_url.strip()
                f_lower = f_clean.lower()
                vcodec = fmt.get('vcodec')
                acodec = fmt.get('acodec')
                if vcodec == 'none' and acodec == 'none':
                    continue
                if _is_hls_candidate(f_lower, proto) and hls_url is None:
                    hls_url = f_clean
                elif _is_flv_candidate(f_lower, proto, ext) and not _is_dash_candidate(f_lower, proto) and flv_url is None:
                    flv_url = f_clean
                elif vcodec != 'none' and video_url is None:
                    video_url = f_clean
                elif fallback_url is None:
                    fallback_url = f_clean

    if hls_only:
        return hls_url or flv_url
    return hls_url or flv_url or dash_manifest or other_manifest or video_url or fallback_url

@Plugin.download(regexp=VALID_URL_LIVE)
class YoutubeLive(DownloadBase):
    def __init__(self, fname, url, suffix='flv'):
        super().__init__(fname, url, suffix)
        self.youtube_cookie = (config.get('user') or {}).get('youtube_cookie')
        self.cache_dir = f"./cache/{self.__class__.__name__}/{self.fname}"
        self.__webpage_url = None

    async def acheck_stream(self, is_check=False):
        ydl_opts = {
            'download_archive': f"{self.cache_dir}/archive.txt",
            'cookiefile': self.youtube_cookie,
            'ignoreerrors': True,
            'extractor_retries': 0,
            'proxy': proxy,
        }
        info = None
        try:
            def _extract_live_info():
                with track_yt_dlp_job():
                    ydl_mod = _resolve_yt_dlp()
                    opts = build_youtube_ydl_opts(ydl_opts, cfg=config, for_download=False)
                    with ydl_mod.YoutubeDL(opts) as ydl:
                        return ydl.extract_info(self.url, download=False)

            info = await asyncio.to_thread(_extract_live_info)
            if not isinstance(info, dict):
                logger.debug(f"{self.plugin_msg}: 获取错误")
                return False
            if info.get('live_status') != 'is_live':
                logger.debug(f"{self.plugin_msg}: 直播未开启或已结束")
                return False
            self.room_title = info.get('fulltitle') or info.get('title') or self.fname
            self.live_cover_url = info.get('thumbnail')
            self.__webpage_url = info.get('webpage_url') or self.url
            use_hls_only = (not is_check) and (self.downloader == 'stream-gears')
            self.raw_stream_url = _extract_live_stream_url(info, hls_only=use_hls_only)
            if not self.__webpage_url:
                logger.error(f"{self.plugin_msg}: 提取错误，缺少有效的 webpage_url -> {info}")
                return False
            if not is_check and self.downloader == 'stream-gears' and not self.raw_stream_url:
                logger.error(
                    f"{self.plugin_msg}: stream-gears 下载器未能提取到有效直播流地址 (manifest_url/formats)"
                )
                return False
        except KeyError:
            logger.error(f"{self.plugin_msg}: 提取错误 -> {info}")
            return False
        except Exception as e:
            logger.error(f"{self.plugin_msg}: 提取错误 -> {e}")
            return False
        return True

    def download(self):
        # 归档后封面不允许下载，需提前下载
        # self.use_live_cover = True
        if self.use_live_cover:
            # 后台下载封面
            cover_thread = threading.Thread(
                target=self.download_cover,
                args=(self.fname,),
                daemon=True
            )
            cover_thread.start()

        # 清理缓存
        # os.remove(f"{self.cache_dir}/archive.txt")

        # self.downloader = 'ytarchive'

        # 检查 cache_dir 属性是否存在，如果不存在则创建
        if not hasattr(self, 'cache_dir'):
            self.cache_dir = f"./cache/{self.__class__.__name__}/{self.fname}"

        # stream-gears 和 streamlink(sync-downloader) 交给父类下载器来支持分段
        if self.downloader in ['stream-gears', 'streamlink', 'sync-downloader']:
            if self.downloader != 'stream-gears' and self.__webpage_url:
                # 让 streamlink 自行提取
                self.raw_stream_url = self.__webpage_url
                # pass
            return super().download()

        filename = self.gen_download_filename(is_fmt=True)
        yta_opts = {
            'temporary-dir': self.cache_dir,
            'threads': 3,
            'output': f"{filename}.{self.suffix}",
            'proxy': proxy,
            'cookies': self.youtube_cookie,
            'add-metadata': True,
            'newline': True,
        }
        ydl_opts = {
            'outtmpl': f"{self.cache_dir}/{filename}.%(ext)s",
            'cookiefile': self.youtube_cookie,
            'break_on_reject': True,
            'format': 'best',
            'proxy': proxy,
        }

        download_ok = True
        if self.downloader == 'ytarchive':
            if self._stop_event.is_set():
                return False
            proc = None
            download_ok = False
            cmd_args = ['ytarchive']
            for key, value in yta_opts.items():
                if value is True:
                    cmd_args.append(f'--{key}')
                elif value is not None:
                    cmd_args.append(f'--{key}')
                    cmd_args.append(str(value))
            cmd_args = [*cmd_args, self.__webpage_url, 'best']
            print(cmd_args)
            try:
                popen_kwargs = {
                    'stdout': subprocess.PIPE,
                    'stderr': subprocess.STDOUT,
                    # text=True
                }
                preexec_fn = _build_pdeathsig_preexec_fn()
                if preexec_fn is not None:
                    popen_kwargs['preexec_fn'] = preexec_fn
                proc = subprocess.Popen(
                    cmd_args,
                    **popen_kwargs,
                )
                self._register_proc(proc)
                if proc.stdout is not None:
                    for line in iter(proc.stdout.readline, b''):
                        decoded_line = line.decode('utf-8', errors='replace').rstrip()
                        if _is_disk_full_error(decoded_line):
                            self._disk_full_triggered = True
                            logger.error(f"{self.plugin_msg}: ytarchive 检测到磁盘写满错误 ({decoded_line})，立即终止以止损")
                            self._send_proc_graceful_stop(proc)
                            break
                        if 'Video Fragments:' in decoded_line:
                            print(f'\r{decoded_line}', end='', flush=True)
                        else:
                            print(decoded_line)
                proc.wait(timeout=20)
                download_ok = (not self._stop_event.is_set()) and (not getattr(self, '_disk_full_triggered', False)) and proc is not None and proc.returncode == 0
                if not download_ok and not self._stop_event.is_set() and not getattr(self, '_disk_full_triggered', False):
                    logger.error(f"{self.plugin_msg}: ytarchive 异常退出 (returncode={proc.returncode})")
            except Exception as e:
                download_ok = False
                if _is_disk_full_error(e):
                    self._disk_full_triggered = True
                logger.error(f"{self.plugin_msg}: {e}")
            finally:
                if proc is not None:
                    self._unregister_proc(proc)
                    if proc.stdout is not None:
                        try:
                            proc.stdout.close()
                        except Exception:
                            pass
                    try:
                        if proc.poll() is None:
                            proc.terminate()
                            try:
                                proc.wait(timeout=20)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                proc.wait()
                    except Exception as e:
                        logger.error(f"{self.plugin_msg}: 结束 ytarchive 进程失败 -> {e}")
                if not download_ok:
                    yta_out = yta_opts.get('output')
                    if yta_out and os.path.isfile(yta_out):
                        try:
                            out_size = os.path.getsize(yta_out)
                        except OSError:
                            out_size = 0
                        min_valid = max(0, int(MIN_VALID_MEDIA_BYTES))
                        if out_size == 0 or (getattr(self, '_disk_full_triggered', False) and out_size < min_valid):
                            reason = 'ytarchive 0 字节空文件' if out_size == 0 else 'ytarchive 磁盘满残片'
                            self._remove_invalid_media_file(yta_out, out_size, reason=reason)
        else:
            try:
                with track_yt_dlp_job():
                    ydl_mod = _resolve_yt_dlp()
                    opts = build_youtube_ydl_opts(ydl_opts, cfg=config, for_download=True)
                    try:
                        with ydl_mod.YoutubeDL(opts) as ydl:
                            ydl.download([self.__webpage_url])
                            # 下载成功的情况下移动到运行目录
                            if os.path.exists(self.cache_dir):
                                for file in os.listdir(self.cache_dir):
                                    shutil.move(f'{self.cache_dir}/{file}', '.')
                    except ydl_mod.DownloadError as e:
                        if _is_disk_full_error(e) or _is_disk_full_error(getattr(e, 'msg', '')):
                            self._disk_full_triggered = True
                        if 'ffmpeg is not installed' in e.msg:
                            logger.error(f"{self.plugin_msg}: ffmpeg未安装，无法下载")
                        else:
                            logger.error(f"{self.plugin_msg}: {e.msg}")
                        return False
            finally:
                # 清理意外退出可能产生的多余文件
                try:
                    if os.path.exists(self.cache_dir):
                        shutil.rmtree(self.cache_dir)
                except:
                    logger.error(f"{self.plugin_msg}: 清理残留文件失败 -> {self.cache_dir}")

        if self.use_live_cover and cover_thread.is_alive():
            cover_thread.join(timeout=20)

        return download_ok


    @staticmethod
    def get_video_id_from_archive(file_path):
        if not os.path.exists(file_path):
            return None
        with open(file_path, 'r+', encoding='utf-8') as f:
            return f.read().strip().split(" ")[-1]


@Plugin.download(regexp=VALID_URL_BASE)
class Youtube(DownloadBase):
    def __init__(self, fname, url, suffix='flv'):
        super().__init__(fname, url, suffix)
        self.ytb_danmaku = config.get('ytb_danmaku', False)
        self.youtube_cookie = (config.get('user') or {}).get('youtube_cookie')
        self.youtube_prefer_vcodec = config.get('youtube_prefer_vcodec')
        self.youtube_prefer_acodec = config.get('youtube_prefer_acodec')
        self.youtube_max_resolution = config.get('youtube_max_resolution')
        self.youtube_max_videosize = config.get('youtube_max_videosize')
        self.youtube_before_date = config.get('youtube_before_date')
        self.youtube_after_date = config.get('youtube_after_date')
        self.youtube_enable_download_live = config.get('youtube_enable_download_live', True)
        self.youtube_enable_download_playback = config.get('youtube_enable_download_playback', True)
        self.is_live = False
        # 需要下载的 url
        self.download_url = None

    async def acheck_stream(self, is_check=False):
        def _check_sync():
            with track_yt_dlp_job():
                ydl_mod = _resolve_yt_dlp()
                DateRange = ydl_mod.utils.DateRange
                check_opts = build_youtube_ydl_opts({
                    'download_archive': 'archive.txt',
                    'cookiefile': self.youtube_cookie,
                    'ignoreerrors': True,
                    'extractor_retries': 0,
                    'proxy': proxy,
                }, cfg=config, for_download=False)
                return _run_check_with_ydl(ydl_mod, DateRange, check_opts)

        def _run_check_with_ydl(ydl_mod, DateRange, check_opts):
            with ydl_mod.YoutubeDL(check_opts) as ydl:
                # 获取信息的时候不要过滤
                ydl_archive = copy.deepcopy(ydl.archive)
                ydl.archive = set()
                if self.download_url is not None:
                    # 直播在重试的时候特别处理
                    info = ydl.extract_info(self.download_url, download=False)
                else:
                    info = ydl.extract_info(self.url, download=False, process=False)
                if type(info) is not dict:
                    logger.warning(f"{Youtube.__name__}: {self.url}: 获取错误")
                    return False

                cache = KVFileStore(f"./cache/youtube/{self.fname}.txt")

                def loop_entries(entrie):
                    if type(entrie) is not dict:
                        return None
                    elif entrie.get('_type') == 'playlist':
                        # 播放列表递归
                        for e in entrie.get('entries'):
                            le = loop_entries(e)
                            if type(le) is dict:
                                return le
                            elif le == "stop":
                                return None
                    elif type(entrie) is dict:
                        # is_upcoming 等待开播 is_live 直播中 was_live结束直播(回放)
                        if entrie.get('live_status') == 'is_upcoming':
                            return None
                        elif entrie.get('live_status') == 'is_live':
                            # 未开启直播下载忽略
                            if not self.youtube_enable_download_live:
                                return None
                        elif entrie.get('live_status') == 'was_live':
                            # 未开启回放下载忽略
                            if not self.youtube_enable_download_playback:
                                return None

                        # 检测是否已下载
                        if ydl._make_archive_id(entrie) in ydl_archive:
                            # 如果已下载但是还在直播则不算下载
                            if entrie.get('live_status') != 'is_live':
                                return None

                        upload_date = cache.query(entrie.get('id'))
                        if upload_date is None:
                            if entrie.get('upload_date') is not None:
                                upload_date = entrie['upload_date']
                            else:
                                entrie = ydl.extract_info(entrie.get('url'), download=False, process=False)
                                if type(entrie) is dict and entrie.get('upload_date') is not None:
                                    upload_date = entrie['upload_date']

                            # 时间是必然存在的如果不存在说明出了问题 暂时跳过
                            if upload_date is None:
                                return None
                            else:
                                cache.add(entrie.get('id'), upload_date)

                        if self.youtube_after_date is not None and upload_date < self.youtube_after_date:
                            return 'stop'

                        # 检测时间范围
                        if upload_date not in DateRange(self.youtube_after_date, self.youtube_before_date):
                            return None

                        return entrie
                    return None

                download_entry: Optional[dict] = loop_entries(info)
                if type(download_entry) is dict:
                    if download_entry.get('live_status') == 'is_live':
                        self.is_download = False
                        self.room_title = download_entry.get('title')
                    else:
                        self.is_download = True
                    if not is_check:
                        if download_entry.get('_type') == 'url':
                            download_entry = ydl.extract_info(download_entry.get('url'), download=False, process=False)
                        self.room_title = download_entry.get('title')
                        self.live_cover_url = download_entry.get('thumbnail')
                        self.download_url = download_entry.get('webpage_url')
                        # self.is_live = download_entry.get('live_status') == 'is_live'
                    return True
                else:
                    return False

        return await asyncio.to_thread(_check_sync)

    def download(self):
        filename = self.gen_download_filename(is_fmt=True)
        # ydl下载的文件在下载失败时不可控
        # 临时存储在其他地方
        download_dir = f'./cache/temp/youtube/{filename}'
        ydl = None
        try:
            with track_yt_dlp_job():
                ydl_mod = _resolve_yt_dlp()
                ydl_opts = {
                    'outtmpl': f'{download_dir}/{filename}.%(ext)s',
                    'cookiefile': self.youtube_cookie,
                    'break_on_reject': True,
                    'download_archive': 'archive.txt',
                    'format': 'bestvideo',
                    # 'proxy': proxyUrl,
                }

                if self.youtube_prefer_vcodec is not None:
                    ydl_opts['format'] += f"[vcodec~='^({self.youtube_prefer_vcodec})']"
                if self.youtube_max_videosize is not None and self.is_download:
                    # 直播时无需限制文件大小
                    ydl_opts['format'] += f"[filesize<{self.youtube_max_videosize}]"
                if self.youtube_max_resolution is not None:
                    ydl_opts['format'] += f"[height<={self.youtube_max_resolution}]"
                ydl_opts['format'] += "+bestaudio"
                if self.youtube_prefer_acodec is not None:
                    ydl_opts['format'] += f"[acodec~='^({self.youtube_prefer_acodec})']"
                # 不能由yt_dlp创建会占用文件夹
                if not os.path.exists(download_dir):
                    os.makedirs(download_dir)
                opts = build_youtube_ydl_opts(ydl_opts, cfg=config, for_download=True)
                try:
                    with ydl_mod.YoutubeDL(opts) as ydl:
                        if not self.is_download:
                            # 直播模式不过滤但是能写入过滤
                            ydl.archive = set()
                        ydl.download([self.download_url])
                except ydl_mod.DownloadError as e:
                    if 'Requested format is not available' in e.msg:
                        logger.error(f"{Youtube.__name__}: {self.url}: 无法获取到流，请检查vcodec,acodec,height,filesize设置")
                    elif 'ffmpeg is not installed' in e.msg:
                        logger.error(f"{Youtube.__name__}: {self.url}: ffmpeg未安装，无法下载")
                    else:
                        logger.error(f"{Youtube.__name__}: {self.url}: {e.msg}")
                    return False
                # 下载成功的情况下移动到运行目录
                for file in os.listdir(download_dir):
                    shutil.move(f'{download_dir}/{file}', '.')
        finally:
            # 清理意外退出可能产生的多余文件
            try:
                del ydl
                shutil.rmtree(download_dir)
            except:
                logger.error(f"{Youtube.__name__}: {self.url}: 清理残留文件失败，请手动删除{download_dir}")
        return True


class KVFileStore:
    def __init__(self, file_path):
        self.file_path = file_path
        self.cache = {}
        self._preload_data()

    def _ensure_file_and_folder_exists(self):
        folder_path = os.path.dirname(self.file_path)
        # 如果文件夹不存在，则创建文件夹
        if not os.path.exists(folder_path):
            os.makedirs(folder_path)
        # 如果文件不存在，则创建空文件
        if not os.path.exists(self.file_path):
            open(self.file_path, "w").close()

    def _preload_data(self):
        self._ensure_file_and_folder_exists()
        with open(self.file_path, "r", encoding="utf-8") as f:
            for line in f:
                k, v = line.strip().split("=")
                self.cache[k] = v

    def add(self, key, value):
        with open(self.file_path, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")
        # 更新缓存
        self.cache[key] = value

    def query(self, key, default=None):
        if key in self.cache:
            return self.cache[key]
        return default
