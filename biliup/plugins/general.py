import asyncio
from threading import Event
from ykdl.common import url_to_module

from biliup.common.youtube_tools import get_yt_dlp, track_yt_dlp_job
from ..engine.download import DownloadBase
from . import logger

yt_dlp = get_yt_dlp()


def _resolve_yt_dlp():
    global yt_dlp
    latest = get_yt_dlp()
    if latest is not yt_dlp and getattr(yt_dlp, '__name__', None) == 'yt_dlp':
        yt_dlp = latest
    return yt_dlp


class YDownload(DownloadBase):
    def __init__(self, fname, url, suffix='flv'):
        super().__init__(fname, url, suffix)
        self.ydl_opts = {}

    def _check_stream_sync(self):
        with track_yt_dlp_job():
            ydl_mod = _resolve_yt_dlp()
            try:
                self.get_sinfo(ydl_mod=ydl_mod)
                return True
            except ydl_mod.utils.DownloadError:
                logger.debug('%s未开播或读取下载信息失败' % self.fname)
                return False

    async def acheck_stream(self, is_check=False):
        return await asyncio.to_thread(self._check_stream_sync)

    def get_sinfo(self, ydl_mod=None):
        info_list = []
        with track_yt_dlp_job():
            ydl_mod = ydl_mod or _resolve_yt_dlp()
            with ydl_mod.YoutubeDL() as ydl:
                if self.url:
                    info = ydl.extract_info(self.url, download=False)
                else:
                    logger.debug('%s不存在' % self.__class__.__name__)
                    return
                for i in info['formats']:
                    info_list.append(i['format_id'])
                logger.debug(info_list)
        return info_list

    def download(self):
        with track_yt_dlp_job():
            ydl_mod = _resolve_yt_dlp()
            try:
                filename = self.gen_download_filename(is_fmt=True) + '.' + self.suffix
                self.ydl_opts = {'outtmpl': filename}
                with ydl_mod.YoutubeDL(self.ydl_opts) as ydl:
                    ydl.download([self.url])
            except ydl_mod.utils.DownloadError:
                return 1
        return 0


class SDownload(DownloadBase):
    def __init__(self, fname, url, suffix='mp4'):
        super().__init__(fname, url, suffix)
        self.stream = None
        self.flag = Event()

    async def acheck_stream(self, is_check=False):
        logger.debug(self.fname)
        import streamlink
        try:
            streams = streamlink.streams(self.url)
            if streams:
                self.stream = streams["best"]
                fd = self.stream.open()
                fd.close()
                # streams.close()
                return True
        except streamlink.StreamlinkError:
            return

    def download(self):
        filename = self.gen_download_filename(is_fmt=True) + '.' + self.suffix
        # fd = stream.open()
        try:
            with self.stream.open() as fd:
                with open(filename + '.part', 'wb') as file:
                    for f in fd:
                        file.write(f)
                        if self.flag.is_set():
                            # self.flag.clear()
                            return 1
                    return 0
        except OSError:
            self.download_file_rename(filename + '.part', filename)
            raise


class Generic(DownloadBase):
    def __init__(self, fname, url, suffix='flv'):
        super().__init__(fname, url, suffix)
        self.handler = self

    async def acheck_stream(self, is_check=False):
        logger.debug(self.fname)
        try:
            site, url = url_to_module(self.url)
            info = site.parser(url)
            stream_id = info.stream_types[0]
            urls = info.streams[stream_id]['src']
            self.raw_stream_url = urls[0]
        # print(info.title)
        except:
            handlers = [YDownload(self.fname, self.url, 'mp4'), SDownload(self.fname, self.url, 'flv')]
            for handler in handlers:
                if await handler.acheck_stream():
                    self.handler = handler
                    self.suffix = handler.suffix
                    return True
            return False
        return True

    def download(self):
        if self.handler == self:
            return super(Generic, self).download()
        return self.handler.download()


__plugin__ = Generic
