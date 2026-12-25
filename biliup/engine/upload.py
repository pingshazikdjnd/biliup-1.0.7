import logging
import os
import pathlib
import shutil
import threading

from typing import NamedTuple, Optional, List

from biliup.common.tools import NamedLock, get_file_create_timestamp
from biliup.config import config
from biliup.database import models
from biliup.database.db import SessionLocal

logger = logging.getLogger('biliup')


class UploadBase:
    _claim_state = threading.local()

    class FileInfo(NamedTuple):
        video: str
        danmaku: Optional[str]

    def __init__(self, principal, data, persistence_path=None, postprocessor=None):
        self.principal = principal
        self.persistence_path = persistence_path
        self.data: dict = data
        self.post_processor = postprocessor
        self.last_claimed_videos: List[str] = []

    @classmethod
    def reset_last_claimed_videos(cls) -> None:
        cls._claim_state.last_claimed_videos = None

    @classmethod
    def get_last_claimed_videos(cls) -> Optional[List[str]]:
        return getattr(cls._claim_state, 'last_claimed_videos', None)

    # 此方法会返回文件列表中上传次数最大文件的上传次数
    @staticmethod
    def get_max_upload_count(filelist: List[FileInfo]) -> int:
        from biliup.handler import event_manager
        with NamedLock("file_upload_count"):
            file_upload_count = event_manager.context.setdefault('file_upload_count', {})
            existing_files = set(os.listdir('.'))
            for file_name in existing_files:
                if file_name not in file_upload_count:
                    file_upload_count[file_name] = 0
            for file_name in list(file_upload_count):
                if file_name not in existing_files:
                    del file_upload_count[file_name]
            max_count = 0
            for item in filelist:
                if item.video not in existing_files:
                    continue
                cur_count = file_upload_count.get(item.video, 0)
                if cur_count > max_count:
                    max_count = cur_count
                file_upload_count[item.video] = cur_count + 1
        return max_count

    @staticmethod
    def _is_streamer_recording(index) -> bool:
        from biliup.handler import event_manager
        plugin_info = event_manager.context.get('PluginInfo')
        if plugin_info is None:
            return False
        url_status = getattr(plugin_info, 'url_status', {}) or {}
        streamer_url = config.get('streamers', {}).get(index, {}).get('url')
        if isinstance(streamer_url, (list, tuple, set)):
            if any(url_status.get(u) == 1 for u in streamer_url):
                return True
        elif streamer_url and url_status.get(streamer_url) == 1:
            return True
        inverted_index = getattr(plugin_info, 'inverted_index', {}) or {}
        for u, s_name in inverted_index.items():
            if s_name == index and url_status.get(u) == 1:
                return True
        return False

    @staticmethod
    def file_list(index) -> List[FileInfo]:
        from biliup.handler import event_manager
        media_extensions = ['.mp4', '.flv', '.3gp', '.webm', '.mkv', '.ts']

        # 获取文件列表
        file_list = []
        # 数据库中保存的文件名（完整文件名与 stem）
        save_names = set()
        save_stems = set()
        cwd_entries = [
            file_name for file_name in os.listdir('.')
            if os.path.isfile(file_name)
        ]
        with SessionLocal() as db:
            db_files = (
                db.query(models.FileList.file)
                .join(models.StreamerInfo, models.FileList.streamer_info_id == models.StreamerInfo.id)
                .filter(models.StreamerInfo.name == index)
                .all()
            )
            for (file_name,) in db_files:
                if not file_name:
                    continue
                norm = os.path.basename(file_name)
                clean = norm[:-5] if norm.endswith('.part') else norm
                save_names.add(clean)
                save_stems.add(pathlib.Path(clean).stem)

            # 仅对当前目录里通过子串初筛且未在当前主播 DB 精确命中的候选文件，按需核查是否归属其他主播
            ambiguous_names = set()
            ambiguous_stems = set()
            for file_name in cwd_entries:
                base_name = file_name[:-5] if file_name.endswith('.part') else file_name
                if base_name in save_names:
                    continue
                file_stem = pathlib.Path(base_name).stem
                if file_stem in save_stems or index in file_name:
                    ambiguous_names.add(base_name)
                    ambiguous_names.add(f'{base_name}.part')
                    if base_name.endswith('.xml'):
                        ambiguous_stems.add(file_stem)

            other_owned_names = set()
            other_owned_stems = set()
            if ambiguous_names:
                other_db_files = (
                    db.query(models.FileList.file)
                    .join(models.StreamerInfo, models.FileList.streamer_info_id == models.StreamerInfo.id)
                    .filter(
                        models.StreamerInfo.name != index,
                        models.FileList.file.in_(ambiguous_names),
                    )
                    .all()
                )
                for (file_name,) in other_db_files:
                    if not file_name:
                        continue
                    norm = os.path.basename(file_name)
                    clean = norm[:-5] if norm.endswith('.part') else norm
                    if clean not in save_names:
                        other_owned_names.add(clean)
                        stem = pathlib.Path(clean).stem
                        if stem not in save_stems:
                            other_owned_stems.add(stem)

            # 若目录中存在伴随 .xml（不会入库 FileList），额外核查同 stem 的其他扩展名视频是否归属其他主播
            missing_xml_stems = ambiguous_stems - other_owned_stems - save_stems
            if missing_xml_stems:
                stem_candidates = set()
                for stem in missing_xml_stems:
                    for ext in media_extensions:
                        stem_candidates.add(f'{stem}{ext}')
                        stem_candidates.add(f'{stem}{ext}.part')
                xml_owner_files = (
                    db.query(models.FileList.file)
                    .join(models.StreamerInfo, models.FileList.streamer_info_id == models.StreamerInfo.id)
                    .filter(
                        models.StreamerInfo.name != index,
                        models.FileList.file.in_(stem_candidates),
                    )
                    .all()
                )
                for (file_name,) in xml_owner_files:
                    if not file_name:
                        continue
                    norm = os.path.basename(file_name)
                    clean = norm[:-5] if norm.endswith('.part') else norm
                    stem = pathlib.Path(clean).stem
                    if stem not in save_stems:
                        other_owned_stems.add(stem)

        for file_name in cwd_entries:
            base_name = file_name[:-5] if file_name.endswith('.part') else file_name
            file_stem = pathlib.Path(base_name).stem
            if base_name in other_owned_names:
                continue
            if base_name.endswith('.xml') and file_stem in other_owned_stems:
                continue
            if base_name in save_names or file_stem in save_stems or index in file_name:
                file_list.append(file_name)
        if len(file_list) == 0:
            return []

        file_list = sorted(file_list, key=lambda x: get_file_create_timestamp(x))

        # 正在上传的文件列表（加锁快照避免并发遍历竞态）
        with NamedLock('upload_filename'):
            upload_filename = set(event_manager.context.get('upload_filename', []))

        results = []
        skipped_part_names = set()
        for i, file in enumerate(file_list):
            old_name = file
            if file.endswith('.part'):
                if UploadBase._is_streamer_recording(index):
                    skipped_part_names.add(os.path.splitext(file[:-5])[0])
                    logger.debug(f'{index} 正在录制中，跳过 .part 文件: {file}')
                    continue
                file = os.path.splitext(file)[0]

            name, ext = os.path.splitext(file)
            # 过滤正在上传的
            if name in upload_filename:
                continue
            # 过滤不是视频的
            if ext not in media_extensions:
                continue

            if old_name != file:
                if UploadBase._is_streamer_recording(index):
                    skipped_part_names.add(name)
                    logger.debug(f'{index} 正在录制中，跳过 .part 文件: {old_name}')
                    continue
                logger.info(f'{old_name} 已更名为 {file}')
                shutil.move(old_name, file)
                file_list[i] = file

            file_size = os.path.getsize(file) / 1024 / 1024
            threshold = config.get('filtering_threshold', 0)
            if file_size <= threshold:
                os.remove(file)
                logger.info(f'过滤删除 - {file}')
                continue

            video = file
            danmaku = None
            if f'{name}.xml' in file_list:
                danmaku = f'{name}.xml'

            result = UploadBase.FileInfo(video=video, danmaku=danmaku)
            results.append(result)

        # 过滤弹幕
        for file in file_list:
            name, ext = os.path.splitext(file)
            # 过滤正在上传或录制中跳过的文件
            if name in upload_filename or name in skipped_part_names:
                continue
            if ext == '.xml':
                have_video = False
                for result in results:
                    if result.danmaku == file:
                        have_video = True
                        break
                if not have_video:
                    logger.info(f'无视频，过滤删除 - {file}')
                    UploadBase.remove_file(file)
        return results

    @staticmethod
    def remove_filelist(file_list: List[FileInfo]):
        for f in file_list:
            UploadBase.remove_file(f.video)
            if f.danmaku is not None:
                UploadBase.remove_file(f.danmaku)

    @staticmethod
    def remove_file(file: str):
        try:
            os.remove(file)
            logger.info(f'删除 - {file}')
        except:
            logger.warning(f'删除失败 - {file}')

    def upload(self, file_list: List[FileInfo]) -> List[FileInfo]:
        raise NotImplementedError()

    def start(self, allowed_files=None):
        from biliup.handler import event_manager
        self.last_claimed_videos = []
        UploadBase._claim_state.last_claimed_videos = []
        # 保证一个name同时只有一个上传线程扫描文件列表
        lock = NamedLock(f'upload_file_list_{self.principal}')
        lock_acquired = False
        upload_filename_list = []
        try:
            lock.acquire()
            lock_acquired = True
            file_list = UploadBase.file_list(self.principal)
            if allowed_files is not None:
                order_index = {path: idx for idx, path in enumerate(allowed_files)}
                file_list = [f for f in file_list if f.video in order_index]
                file_list.sort(key=lambda f: order_index[f.video])

            if len(file_list) > 0:
                claimed_files = []
                with NamedLock('upload_filename'):
                    current = event_manager.context.setdefault('upload_filename', [])
                    in_flight = set(current)
                    for f in file_list:
                        base_name = os.path.normpath(os.path.splitext(f.video)[0])
                        if base_name in in_flight:
                            logger.debug(f'文件 {f.video} 已在上传队列中，跳过重复上传')
                            continue
                        in_flight.add(base_name)
                        claimed_files.append(f)
                        upload_filename_list.append(base_name)
                    current.extend(upload_filename_list)

                if not claimed_files:
                    return None
                claimed_videos = [f.video for f in claimed_files]
                self.last_claimed_videos = claimed_videos
                UploadBase._claim_state.last_claimed_videos = claimed_videos
                logger.info('准备上传' + self.data["format_title"])
                lock.release()
                lock_acquired = False
                return self.upload(claimed_files)
        finally:
            if upload_filename_list:
                with NamedLock('upload_filename'):
                    current = event_manager.context.setdefault('upload_filename', [])
                    for name in upload_filename_list:
                        try:
                            current.remove(name)
                        except ValueError:
                            pass
            if lock_acquired:
                lock.release()
