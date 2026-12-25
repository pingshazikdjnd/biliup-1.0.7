import json
import logging
import os
import re
import shutil
import requests
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from functools import reduce
from pathlib import Path
from typing import Dict, List, Set, Union

from biliup.config import config
from .app import event_manager, context, pending_download_urls
from .common.flv_repair import (
    is_timestamp_jump_error,
    parse_21588_part_index,
    repair_flv_with_mesio,
)
from .common.notify import is_notify_enabled_value, send_notification
from .common.tools import NamedLock, get_file_birth_timestamp, get_file_create_timestamp, processor
from .common.util import check_timerange
from .database.db import get_stream_info_by_filename, SessionLocal
from .downloader import biliup_download, get_url_generation
from .engine.event import Event
from .engine.upload import UploadBase
from .uploader import upload, fmt_title_and_desc, resolve_streamer_entry

PRE_DOWNLOAD = 'pre_download'
DOWNLOAD = 'download'
DOWNLOADED = 'downloaded'
UPLOAD = 'upload'
UPLOADED = 'uploaded'
logger = logging.getLogger('biliup')

_notified_exhausted_lock = threading.Lock()
_notified_exhausted_files: Dict[str, Set[str]] = {}
_auto_repaired_lock = threading.Lock()
_auto_repaired_videos: Set[str] = set()


def clear_notified_exhausted_files():
    """清理已告警的耗尽/熔断文件记录（主要供测试使用）"""
    with _notified_exhausted_lock:
        _notified_exhausted_files.clear()
    with _auto_repaired_lock:
        _auto_repaired_videos.clear()


_soft_upload_lock = threading.Lock()
_pending_soft_upload_urls: Set[str] = set()
_upload_delay_events: Dict[str, threading.Event] = {}
_upload_shutdown_event = threading.Event()


def request_upload_shutdown() -> None:
    """标记上传阶段停机并唤醒所有处于上传延迟等待中的线程，避免停机期间继续发起新上传。"""
    with _soft_upload_lock:
        _upload_shutdown_event.set()
        for evt in _upload_delay_events.values():
            evt.set()


def reset_upload_shutdown() -> None:
    """重置上传停机标记并清理残留软水位标记（主要供程序重入与单元测试隔离使用）。"""
    with _soft_upload_lock:
        _upload_shutdown_event.clear()
        _pending_soft_upload_urls.clear()


def is_upload_shutdown_requested() -> bool:
    return _upload_shutdown_event.is_set()


def clear_pending_soft_upload_urls():
    """清理待处理的软水位上传标记与延迟唤醒事件（主要供测试使用）"""
    with _soft_upload_lock:
        _pending_soft_upload_urls.clear()
        for evt in _upload_delay_events.values():
            evt.set()
        _upload_delay_events.clear()


def _mark_pending_soft_upload(url: str) -> None:
    if not url:
        return
    with _soft_upload_lock:
        _pending_soft_upload_urls.add(url)
        evt = _upload_delay_events.get(url)
        if evt is not None:
            evt.set()


def _consume_pending_soft_upload(url: str) -> bool:
    if not url:
        return False
    with _soft_upload_lock:
        if url in _pending_soft_upload_urls:
            _pending_soft_upload_urls.discard(url)
            return True
        return False


def _wait_upload_delay(url: str, delay: int) -> bool:
    """等待上传延迟；若等待前或等待期间收到软水位标记则立即返回 True（收到停机信号则提前唤醒并返回 False）。"""
    delay_event = threading.Event()
    with _soft_upload_lock:
        if _upload_shutdown_event.is_set():
            return False
        if url in _pending_soft_upload_urls:
            _pending_soft_upload_urls.discard(url)
            return True
        _upload_delay_events[url] = delay_event
    woken_by_soft = False
    try:
        delay_event.wait(timeout=delay)
    finally:
        with _soft_upload_lock:
            if _upload_delay_events.get(url) is delay_event:
                _upload_delay_events.pop(url, None)
            if not _upload_shutdown_event.is_set():
                woken_by_soft = url in _pending_soft_upload_urls
                if woken_by_soft:
                    _pending_soft_upload_urls.discard(url)
    return woken_by_soft


def _rollback_file_upload_counts(items: List[UploadBase.FileInfo]) -> None:
    if not items:
        return
    with NamedLock("file_upload_count"):
        file_upload_count = context.setdefault('file_upload_count', {})
        for item in items:
            if item.video in file_upload_count:
                file_upload_count[item.video] = max(0, file_upload_count[item.video] - 1)


def _mark_notified_exhausted(
    name: str,
    file_list: List[UploadBase.FileInfo],
    max_upload_limit: int,
    *,
    all_files: bool = False,
) -> Set[str]:
    if all_files:
        exhausted_videos = {item.video for item in file_list}
    else:
        with NamedLock("file_upload_count"):
            file_upload_count = context.setdefault('file_upload_count', {})
            exhausted_videos = {
                item.video for item in file_list
                if file_upload_count.get(item.video, 0) >= max_upload_limit
            }
        if not exhausted_videos:
            exhausted_videos = {item.video for item in file_list}
    if not exhausted_videos:
        return set()
    with _notified_exhausted_lock:
        existing = _notified_exhausted_files.setdefault(name, set())
        newly_marked = exhausted_videos - existing
        existing.update(newly_marked)
        return newly_marked


def _unmark_notified_exhausted(name: str, videos: Set[str]) -> None:
    if not videos:
        return
    with _notified_exhausted_lock:
        existing = _notified_exhausted_files.get(name)
        if not existing:
            return
        existing.difference_update(videos)
        if not existing:
            _notified_exhausted_files.pop(name, None)


# @event_manager.register(CHECK, block='Asynchronous3')


@event_manager.register(PRE_DOWNLOAD, block='Asynchronous1')
def pre_processor(name, url):
    plugin_info = context["PluginInfo"]
    url_status = plugin_info.url_status
    with NamedLock('download_dispatch'):
        inverted_index = getattr(plugin_info, 'inverted_index', None)
        if inverted_index is not None and inverted_index.get(url) != name:
            pending_download_urls.discard(url)
            logger.debug(f"{name} - {url} 已移除或变更，跳过下载")
            return
        if url_status.get(url) == 1:
            pending_download_urls.discard(url)
            logger.debug(f"{name} - {url} 正在下载中，跳过下载")
            return
        url_status[url] = 1
        pending_download_urls.discard(url)
        gen = get_url_generation(url)

    logger.debug(f"{name} - {url} 开播了准备下载")
    try:
        preprocessor = config['streamers'].get(name, {}).get('preprocessor')
        if preprocessor:
            processor(preprocessor, json.dumps({
                "name": name,
                "url": url,
                "start_time": int(time.time())
            }, ensure_ascii=False))
    except Exception:
        with NamedLock('download_dispatch'):
            url_status[url] = 0 if check_timerange(name, url=url) else 2
            pending_download_urls.discard(url)
        raise
    yield Event(DOWNLOAD, (name, url, gen))


def _resolve_streamer_entry(name: str, url: str = None):
    resolved_name, cfg = resolve_streamer_entry(name, url)
    return resolved_name, (cfg if cfg is not None else {})


def _get_streamer_cfg_by_name_or_url(name: str, url: str = None) -> dict:
    _, cfg = _resolve_streamer_entry(name, url)
    return cfg


def _run_downloaded_processor(stream_info):
    name = stream_info['name']
    url = stream_info['url']
    # 下载后处理 上传前处理
    downloaded_processor = _get_streamer_cfg_by_name_or_url(name, url).get('downloaded_processor')
    if downloaded_processor:
        default_date = time.localtime()
        file_list = UploadBase.file_list(name)
        processor(downloaded_processor, json.dumps({
            "name": name,
            "url": url,
            "room_title": stream_info.get('title', name),
            "start_time": int(time.mktime(stream_info.get('date', default_date))),
            "end_time": int(time.mktime(stream_info.get('end_time', default_date))),
            "file_list": [file.video for file in file_list]
        }, ensure_ascii=False))
        # 后处理完成后重新扫描文件列表


@event_manager.register(DOWNLOAD, block='Asynchronous1')
def process(name, url, expected_gen=None):
    url_status = context['PluginInfo'].url_status
    upload_stream_info = None
    # 下载开始
    try:
        with NamedLock('download_dispatch'):
            url_status[url] = 1
            pending_download_urls.discard(url)
        gen = get_url_generation(url) if expected_gen is None else expected_gen
        _, streamer_cfg = resolve_streamer_entry(name, url)
        if streamer_cfg is None:
            logger.warning(f"主播配置不存在（可能已被删除），跳过下载: {name} - {url}")
            return
        cfg_url = streamer_cfg.get('url')
        url_matches = (
            cfg_url == url
            or (isinstance(cfg_url, (list, tuple, set)) and url in cfg_url)
        )
        if not url_matches:
            logger.warning(f"主播配置 URL 已变更（不再匹配 {url}），跳过下载: {name} - {url}")
            return
        download_cfg = streamer_cfg.copy()
        download_cfg['_expected_download_gen'] = gen
        stream_info = biliup_download(name, url, download_cfg)
        if stream_info is None:
            logger.info(f"下载会话已取消或失效，跳过后续处理与上传: {name} - {url}")
            return
        _run_downloaded_processor(stream_info)
        if stream_info.get('disk_soft_triggered'):
            _mark_pending_soft_upload(stream_info.get('url') or url)
        upload_stream_info = stream_info
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as e:
        logger.exception(f"下载错误: {name} - {e}")
    finally:
        # 下载结束
        with NamedLock('download_dispatch'):
            url_status[url] = 0 if check_timerange(name, url=url) else 2
            pending_download_urls.discard(url)
    if upload_stream_info is not None:
        yield Event(UPLOAD, (upload_stream_info,))


@event_manager.register(DOWNLOADED, block='Asynchronous1')
def processed(stream_info):
    _run_downloaded_processor(stream_info)
    if stream_info.get('disk_soft_triggered'):
        _mark_pending_soft_upload(stream_info.get('url'))
    yield Event(UPLOAD, (stream_info,))


_UNRECOVERABLE_CODE_RE = re.compile(
    r'(?:^|[\s{,"\'(])(?:(?:error\s*)?code["\']?\s*[:=]\s*)?(?:-101|21001|21015|21016|21044|21045)(?=$|[\s},)"\':;，。])'
)
_UNRECOVERABLE_OS_ERROR_RE = re.compile(r'\bos error 2(?![0-9])')


def is_unrecoverable_error(e: Union[Exception, str, None]) -> bool:
    if e is None:
        return False
    if isinstance(e, FileNotFoundError):
        return True
    err_str = str(e).lower()
    unrecoverable_patterns = [
        "未登录",
        "cookie失效",
        "cookie 失效",
        "cookie过期",
        "cookie 过期",
        "cookie已失效",
        "cookie expired",
        "cookie invalid",
        "文件不存在",
        "filenotfound",
        "no such file",
        "cannot find the file",
    ]
    if any(p in err_str for p in unrecoverable_patterns):
        return True
    if _UNRECOVERABLE_OS_ERROR_RE.search(err_str):
        return True
    if is_timestamp_jump_error(e):
        return True
    return bool(_UNRECOVERABLE_CODE_RE.search(err_str))


@contextmanager
def _hold_upload_filename_lock(file_path: str):
    """修复阶段尝试占用 upload_filename；仅当本恢复流程成功登记所有权时才 yield True。"""
    base_name = os.path.normpath(os.path.splitext(file_path)[0])
    added = False
    with NamedLock('upload_filename'):
        current = context.setdefault('upload_filename', [])
        if base_name not in current:
            current.append(base_name)
            added = True
    try:
        yield added
    finally:
        if added:
            with NamedLock('upload_filename'):
                current = context.setdefault('upload_filename', [])
                try:
                    current.remove(base_name)
                except ValueError:
                    pass


def _delete_corrupt_part_and_danmaku(item: UploadBase.FileInfo) -> bool:
    """磁盘空间不足无法修复时，删除明确损坏的分P及其同名弹幕并清理计数；主文件未删除成功时返回 False。"""
    if item.video and os.path.exists(item.video):
        try:
            os.remove(item.video)
            logger.warning(f'已删除损坏分P（磁盘空间不足以修复）: {item.video}')
        except OSError:
            logger.warning(f'删除损坏分P失败: {item.video}', exc_info=True)
            return False
    if os.path.exists(item.video):
        return False
    if item.danmaku and os.path.exists(item.danmaku):
        try:
            os.remove(item.danmaku)
            logger.warning(f'已删除损坏分P关联弹幕: {item.danmaku}')
        except OSError:
            logger.warning(f'删除损坏分P关联弹幕失败: {item.danmaku}', exc_info=True)
    with NamedLock("file_upload_count"):
        file_upload_count = context.setdefault('file_upload_count', {})
        file_upload_count.pop(item.video, None)
    with _auto_repaired_lock:
        _auto_repaired_videos.discard(os.path.abspath(item.video))
    return True


def _transfer_upload_counts(old_video: str, new_videos: List[str]) -> None:
    if not new_videos or new_videos == [old_video]:
        return
    with NamedLock("file_upload_count"):
        file_upload_count = context.setdefault('file_upload_count', {})
        prev = file_upload_count.pop(old_video, 0)
        for new_video in new_videos:
            file_upload_count[new_video] = prev


def _build_unrecoverable_alert_content(name: str, url: str, err: Exception, repair_detail: str = '') -> str:
    if is_timestamp_jump_error(err):
        hint = repair_detail or (
            '检测到视频存在时间戳跳变/需重新压制问题（21588），该批文件已停止自动重试。'
            '可使用 mesio --fix 修复对应分P后重新上传，或在全局设置中开启 auto_repair_flv。'
        )
        return f"主播: {name}\nURL: {url}\n错误信息: {err}\n{hint}"
    return f"主播: {name}\nURL: {url}\n错误信息: {err}\n该批文件已被标记跳过重试，请检查账号状态或Cookie。"


def _attempt_21588_recovery(
    name: str,
    url: str,
    err: Exception,
    affected_files: List[UploadBase.FileInfo],
):
    """收到 21588 且开启 auto_repair_flv 时尝试定位修复目标分P，低磁盘时直接删除坏分P并续传。"""
    target_idx = parse_21588_part_index(err, len(affected_files))
    if target_idx is None:
        return (
            'abort',
            affected_files,
            '多P投稿报错未指明具体损坏分P，为避免误操作已保留全部原文件并熔断重试。',
        )

    target_item = affected_files[target_idx]
    target_name = os.path.basename(target_item.video)
    target_abs = os.path.abspath(target_item.video)
    with _auto_repaired_lock:
        if target_abs in _auto_repaired_videos:
            return (
                'abort',
                affected_files,
                f'第 {target_idx + 1}P（{target_name}）已执行过一次 21588 自动修复，再次提交仍报错，原文件已保留并熔断重试。',
            )

    with _hold_upload_filename_lock(target_item.video) as owned:
        if not owned:
            logger.warning(f"{name} 第 {target_idx + 1}P（{target_name}）正被其他上传流程占用，暂缓修复并跳过本次熔断")
            return ('deferred', affected_files, '')

        outcome = repair_flv_with_mesio(
            target_item.video,
            disk_stop_threshold_gb=config.get('disk_stop_threshold_gb', 0) or 0,
            mesio_path=config.get('mesio_path'),
            stop_event=_upload_shutdown_event,
        )

        if outcome.status == 'repaired':
            repaired_items: List[UploadBase.FileInfo] = []
            for idx_out, out_path in enumerate(outcome.replaced_files):
                if out_path == target_item.video:
                    repaired_items.append(target_item)
                else:
                    xml_candidate = os.path.splitext(out_path)[0] + '.xml'
                    danmaku = xml_candidate if idx_out == 0 and target_item.danmaku and os.path.exists(xml_candidate) else None
                    repaired_items.append(UploadBase.FileInfo(video=out_path, danmaku=danmaku))
            with _auto_repaired_lock:
                for out_path in outcome.replaced_files:
                    _auto_repaired_videos.add(os.path.abspath(out_path))
            _transfer_upload_counts(target_item.video, outcome.replaced_files)
            new_files = affected_files[:target_idx] + repaired_items + affected_files[target_idx + 1:]
            logger.warning(f"{name} 第 {target_idx + 1}P（{target_name}）21588 自动修复完成，立即重传 1 次")
            return ('retry', new_files, '')

        if outcome.status == 'insufficient_disk':
            if not _delete_corrupt_part_and_danmaku(target_item):
                return (
                    'abort',
                    affected_files,
                    f"磁盘空间不足，尝试删除损坏第 {target_idx + 1}P（{target_name}）失败，已熔断后续重试以防重复扫入。",
                )
            remaining_files = [item for idx, item in enumerate(affected_files) if idx != target_idx]
            if remaining_files:
                action_note = f"将立即使用剩余 {len(remaining_files)} 个完好分P自动重传 1 次。"
            else:
                action_note = "该次投稿仅此 1P，已清理并结束本轮上传。"
            send_notification(
                title=f"biliup 磁盘不足丢弃损坏分P告警: {name}",
                content=(
                    f"主播: {name}\nURL: {url}\n"
                    f"第 {target_idx + 1}P（{target_name}）存在时间戳跳变（21588），但{outcome.reason}。\n"
                    f"已直接删除该损坏分P以保护磁盘空间，{action_note}"
                ),
                streamer_name=name,
                error_type="low_disk_corrupt_part_deleted",
            )
            if remaining_files:
                logger.warning(
                    f"{name} 磁盘空间不足，已删除损坏第 {target_idx + 1}P（{target_name}），继续重传剩余 {len(remaining_files)} 个分P"
                )
                return ('retry', remaining_files, '')
            logger.warning(f"{name} 磁盘空间不足，已删除唯一损坏分P（{target_name}），结束本轮上传")
            return ('done_empty', [], '')

        return (
            'abort',
            affected_files,
            f"尝试自动修复第 {target_idx + 1}P（{target_name}）未成功（{outcome.reason}），原文件已保留并熔断后续重试。",
        )


def _date_sort_key(date_val):
    if isinstance(date_val, time.struct_time) or (isinstance(date_val, tuple) and len(date_val) >= 6):
        return tuple(date_val[:6])
    return None


def _pick_earlier_date(current_date, candidate_date):
    cur_key = _date_sort_key(current_date)
    cand_key = _date_sort_key(candidate_date)
    if cand_key is None:
        return current_date
    if cur_key is None or cand_key < cur_key:
        return candidate_date
    return current_date


_FILENAME_DATETIME_RE = re.compile(
    r'((?:19|20)\d{2})[-._](\d{2})[-._](\d{2})[T _-](\d{2})[._:-](\d{2})[._:-](\d{2})'
)


def _parse_filename_struct_time(file_path: str):
    if not file_path:
        return None
    base_name = os.path.basename(file_path)
    stem_input = base_name[:-5] if base_name.endswith('.part') else base_name
    stem = Path(stem_input).stem
    if not stem:
        return None
    matches = list(_FILENAME_DATETIME_RE.finditer(stem))
    for match in reversed(matches):
        year, month, day, hour, minute, second = (int(group) for group in match.groups())
        try:
            return datetime(year, month, day, hour, minute, second).timetuple()
        except ValueError:
            continue
    return None


def _get_file_birth_struct_time(file_path: str):
    if not file_path or not os.path.exists(file_path):
        return None
    try:
        birth_ts = get_file_birth_timestamp(file_path)
        if birth_ts is None:
            return None
        return time.localtime(birth_ts)
    except (OSError, ValueError) as e:
        logger.debug(f"获取文件真实创建时间失败 ({file_path}): {e}")
        return None


def _get_file_create_struct_time(file_path: str):
    if not file_path or not os.path.exists(file_path):
        return None
    try:
        return time.localtime(get_file_create_timestamp(file_path))
    except (OSError, ValueError) as e:
        logger.debug(f"获取文件创建时间失败 ({file_path}): {e}")
        return None


def _resolve_upload_stream_info(stream_info: dict, name: str, file_list: List[UploadBase.FileInfo]) -> dict:
    """以全分段对应的最早开播/开录时间校准 date，并在标题缺失时补全数据库元数据。"""
    if not file_list:
        return stream_info

    earliest_date = stream_info.get("date") if _date_sort_key(stream_info.get("date")) is not None else None
    missing_title = not stream_info.get("title")
    fallback_records = []

    try:
        with SessionLocal() as db:
            for idx, item in enumerate(file_list):
                record = get_stream_info_by_filename(db, item.video, streamer_name=name)
                if record and _date_sort_key(record.get("date")) is not None:
                    segment_date = record["date"]
                else:
                    segment_date = _pick_earlier_date(
                        _parse_filename_struct_time(item.video),
                        _get_file_birth_struct_time(item.video),
                    )
                earliest_date = _pick_earlier_date(earliest_date, segment_date)
                if missing_title and record:
                    fallback_records.append((_date_sort_key(segment_date), idx, record))
    except Exception as e:
        logger.warning(f"反查上传元数据失败 ({name}): {e}")
        for item in file_list:
            segment_date = _pick_earlier_date(
                _parse_filename_struct_time(item.video),
                _get_file_birth_struct_time(item.video),
            )
            earliest_date = _pick_earlier_date(earliest_date, segment_date)

    if _date_sort_key(earliest_date) is None:
        for item in file_list:
            earliest_date = _pick_earlier_date(
                earliest_date,
                _get_file_create_struct_time(item.video),
            )

    fallback_meta: dict = {}
    if missing_title and fallback_records:
        fallback_records.sort(key=lambda entry: (entry[0] is None, entry[0] or (), entry[1]))
        for _, _, record in fallback_records:
            for key, val in record.items():
                if key == "date" or not val:
                    continue
                fallback_meta.setdefault(key, val)

    if missing_title:
        merged = {**fallback_meta, **stream_info, "name": name}
        if not merged.get("title") and fallback_meta.get("title"):
            merged["title"] = fallback_meta["title"]
        if not merged.get("title"):
            merged.pop("title", None)
        if not merged.get("live_cover_path") and fallback_meta.get("live_cover_path"):
            merged["live_cover_path"] = fallback_meta["live_cover_path"]
        if _date_sort_key(earliest_date) is not None:
            merged["date"] = earliest_date
        elif "date" in merged and _date_sort_key(merged["date"]) is None:
            merged.pop("date", None)
        formatted, _ = fmt_title_and_desc(merged, apply_translate=False)
        stream_info.update(formatted)
        if not stream_info.get("title"):
            stream_info.pop("title", None)
        if _date_sort_key(stream_info.get("date")) is None:
            stream_info.pop("date", None)
    elif _date_sort_key(earliest_date) is not None:
        stream_info["date"] = earliest_date
    elif "date" in stream_info and _date_sort_key(stream_info.get("date")) is None:
        stream_info.pop("date", None)

    return stream_info


@event_manager.register(UPLOAD, block='Asynchronous2')
def process_upload(stream_info):
    url = stream_info['url']
    name = stream_info['name']
    if _upload_shutdown_event.is_set():
        logger.info(f'{name} -> {url} 收到停机信号，跳过本次上传')
        return
    url_upload_count = context['url_upload_count']
    is_soft_event = bool(stream_info.get('disk_soft_triggered'))
    # 永远不可能有两个同url的下载线程
    # 可能对同一个url同时发送两次上传事件
    with NamedLock(f"upload_count_{url}"):
        if url_upload_count.get(url, 0) > 0:
            if is_soft_event:
                _mark_pending_soft_upload(url)
            return logger.debug(f'{url} 正在上传中，跳过')
        # from .handler import event_manager, UPLOAD
        # += 不是原子操作
        url_upload_count[url] = url_upload_count.get(url, 0) + 1
    # 上传开始
    try:
        raw_file_list = UploadBase.file_list(name)
        while len(raw_file_list) <= 0 and _consume_pending_soft_upload(url):
            is_soft_event = True
            raw_file_list = UploadBase.file_list(name)
        if len(raw_file_list) <= 0:
            with _notified_exhausted_lock:
                _notified_exhausted_files.pop(name, None)
            logger.debug("无需上传")
            return

        current_videos = {item.video for item in raw_file_list}
        with _notified_exhausted_lock:
            existing_notified = _notified_exhausted_files.get(name)
            if existing_notified is not None:
                pruned = existing_notified & current_videos
                if pruned:
                    _notified_exhausted_files[name] = pruned
                else:
                    _notified_exhausted_files.pop(name, None)

        raw_limit = config.get("max_upload_limit", 999)
        max_upload_limit = 999 if raw_limit is None else int(raw_limit)
        with NamedLock("file_upload_count"):
            file_upload_count = context.setdefault('file_upload_count', {})
            file_list = [
                item for item in raw_file_list
                if file_upload_count.get(item.video, 0) < max_upload_limit
            ]
        file_count = len(file_list)
        if file_count <= 0:
            _consume_pending_soft_upload(url)
            with _notified_exhausted_lock:
                newly_exhausted = current_videos - _notified_exhausted_files.get(name, set())
                if newly_exhausted:
                    _notified_exhausted_files.setdefault(name, set()).update(newly_exhausted)
            if newly_exhausted:
                logger.warning(f"上传次数达到阈值: {name}")
                exhausted_batch = set(newly_exhausted)
                send_notification(
                    title=f"biliup 上传达到重试上限告警: {name}",
                    content=f"主播: {name}\nURL: {url}\n待传文件均已达到重试阈值 ({max_upload_limit})，已停止自动重试。",
                    streamer_name=name,
                    error_type="max_upload_limit_reached",
                    on_failure=lambda vids=exhausted_batch: _unmark_notified_exhausted(name, vids),
                )
            else:
                logger.debug(f"待传文件均已达到重试阈值且已告警过，跳过重复告警: {name}")
            return

        # 上传延迟检测
        pending_soft = _consume_pending_soft_upload(url)
        soft_triggered = is_soft_event or pending_soft
        url_status = context['PluginInfo'].url_status
        waited_delay = False
        woken_by_soft = False
        if not soft_triggered and url_status.get(url) != 2:
            delay = int(config.get('delay') or 0)
            if delay > 0:
                waited_delay = True
                logger.info(f'{name} -> {url} {delay}s 后检测是否上传')
                woken_by_soft = _wait_upload_delay(url, delay)
                if _upload_shutdown_event.is_set():
                    logger.info(f'{name} -> {url} 上传延迟等待因停机唤醒，取消本次上传')
                    return
                if woken_by_soft or _consume_pending_soft_upload(url):
                    soft_triggered = True
                    woken_by_soft = True
                if not soft_triggered and url_status.get(url) == 1:
                    # 上传延迟检测，启用的话会在一段时间后检测是否存在下载任务，若存在则跳过本次上传
                    return logger.info(f'{name} -> {url} 存在下载任务, 跳过本次上传')

        if waited_delay:
            if woken_by_soft:
                refreshed_raw = UploadBase.file_list(name)
                with NamedLock("file_upload_count"):
                    file_upload_count = context.setdefault('file_upload_count', {})
                    file_list = [
                        item for item in refreshed_raw
                        if file_upload_count.get(item.video, 0) < max_upload_limit
                        and os.path.exists(item.video)
                    ]
            else:
                file_list = [item for item in file_list if os.path.exists(item.video)]
            if not file_list:
                logger.debug(f'{name} 延迟结束后待传文件已不存在，跳过本次上传')
                return

        if _upload_shutdown_event.is_set():
            logger.info(f'{name} -> {url} 收到停机信号，取消本次上传')
            return

        stream_info = _resolve_upload_stream_info(stream_info, name, file_list)

        upload_count = UploadBase.get_max_upload_count(file_list)
        filelist = None
        if upload_count < max_upload_limit:
            if _upload_shutdown_event.is_set():
                logger.info(f'{name} -> {url} 收到停机信号，回退计数并取消本次上传')
                _rollback_file_upload_counts(file_list)
                return
            logger.info(f"开始第{upload_count+1}次上传： {name}")

            # 上传webhook部分
            expt = None
            webhook_failed = False
            current_files = list(file_list)
            auto_repair_attempted = False
            repair_detail = ''
            try:
                while True:
                    if _upload_shutdown_event.is_set():
                        logger.info(f'{name} -> {url} 收到停机信号，回退计数并取消本次上传')
                        _rollback_file_upload_counts(current_files)
                        return
                    expt = None
                    try:
                        UploadBase.reset_last_claimed_videos()
                        res_files = upload(stream_info, target_files=[item.video for item in current_files])
                        claimed_videos = UploadBase.get_last_claimed_videos()
                        if res_files:
                            filelist = res_files
                            if claimed_videos is not None:
                                claimed_set = set(claimed_videos)
                                unclaimed_files = [item for item in current_files if item.video not in claimed_set]
                                if unclaimed_files:
                                    _rollback_file_upload_counts(unclaimed_files)
                        else:
                            logger.info(f"{name} 未实际占用待传文件，回退本批重试计数")
                            _rollback_file_upload_counts(current_files)
                        break
                    except Exception as e:
                        claimed_videos = UploadBase.get_last_claimed_videos()
                        expt = e
                        logger.error(f"{name} 上传异常: {e}")
                        if claimed_videos is not None:
                            claimed_set = set(claimed_videos)
                            file_by_video = {item.video: item for item in current_files}
                            affected_files = [file_by_video[v] for v in claimed_videos if v in file_by_video]
                            unclaimed_files = [item for item in current_files if item.video not in claimed_set]
                            if unclaimed_files:
                                _rollback_file_upload_counts(unclaimed_files)
                        else:
                            affected_files = list(current_files)

                        if not affected_files:
                            break

                        if (
                            not auto_repair_attempted
                            and is_timestamp_jump_error(e)
                            and is_notify_enabled_value(config.get('auto_repair_flv', False))
                        ):
                            auto_repair_attempted = True
                            rec_action, next_files, detail = _attempt_21588_recovery(
                                name, url, e, affected_files
                            )
                            if _upload_shutdown_event.is_set():
                                logger.info(f'{name} -> {url} 修复阶段收到停机信号，回退计数并保留原文件')
                                _rollback_file_upload_counts(affected_files)
                                expt = None
                                filelist = None
                                return
                            if detail:
                                repair_detail = detail
                            if rec_action == 'retry':
                                current_files = next_files
                                continue
                            if rec_action == 'deferred':
                                _rollback_file_upload_counts(affected_files)
                                expt = None
                                filelist = None
                                break
                            if rec_action == 'done_empty':
                                expt = None
                                filelist = None
                                break
                        elif auto_repair_attempted and is_timestamp_jump_error(e) and not repair_detail:
                            repair_detail = '已完成一次 21588 自动修复或低磁盘丢弃坏分P重传，但再次提交仍失败，原文件已保留并熔断重试。'

                        if is_unrecoverable_error(e):
                            logger.error(f"{name} 检测到不可自愈上传错误 ({e})，标记该批文件不再重试")
                            with NamedLock("file_upload_count"):
                                file_upload_count = context.setdefault('file_upload_count', {})
                                for item in affected_files:
                                    file_upload_count[item.video] = max_upload_limit
                            marked_videos = _mark_notified_exhausted(name, affected_files, max_upload_limit, all_files=True)
                            send_notification(
                                title=f"biliup 上传不可自愈错误告警: {name}",
                                content=_build_unrecoverable_alert_content(name, url, e, repair_detail=repair_detail),
                                streamer_name=name,
                                error_type="unrecoverable_upload_error",
                                on_failure=lambda vids=marked_videos: _unmark_notified_exhausted(name, vids),
                            )
                        else:
                            if claimed_videos is not None and len(affected_files) < len(current_files):
                                with NamedLock("file_upload_count"):
                                    file_upload_count = context.setdefault('file_upload_count', {})
                                    affected_max_after = max(
                                        (file_upload_count.get(item.video, 0) for item in affected_files),
                                        default=0,
                                    )
                                hit_limit = affected_max_after >= max_upload_limit
                                reported_count = affected_max_after
                            else:
                                hit_limit = upload_count + 1 >= max_upload_limit
                                reported_count = upload_count + 1
                            if hit_limit:
                                logger.warning(f"上传次数达到阈值: {name}")
                                marked_videos = _mark_notified_exhausted(name, affected_files, max_upload_limit)
                                send_notification(
                                    title=f"biliup 上传达到重试上限告警: {name}",
                                    content=f"主播: {name}\nURL: {url}\n部分或全部待传文件重试次数已达到阈值 ({reported_count}/{max_upload_limit})，达到上限的文件将停止自动重试（其余未达上限文件仍会在后续重试）。最后一次错误: {e}",
                                    streamer_name=name,
                                    error_type="max_upload_limit_reached",
                                    on_failure=lambda vids=marked_videos: _unmark_notified_exhausted(name, vids),
                                )
                        break
            finally:
                UploadBase.reset_last_claimed_videos()
                streamer_cfg_for_post = _get_streamer_cfg_by_name_or_url(name, url)
                post_processor = streamer_cfg_for_post.get("postprocessor", None)
                if post_processor is not None and (expt is not None or filelist):
                    for processor in post_processor:
                        if isinstance(processor, dict) and processor.get('webhook') is not None:
                            try:
                                logger.info(f"{name}发送webhook： {processor.get('webhook')}")
                                res = requests.post(
                                    url = processor.get('webhook'),
                                    json = {
                                        "stream_info": {**stream_info, **streamer_cfg_for_post},
                                        "caught_error": str(expt) if expt else ""
                                    },
                                    timeout = 15
                                ).text
                                logger.info(f"{name}发送webhook： {res}")
                                if res != "success":
                                    webhook_failed = True
                                    logger.warning(f"{name} webhook 返回非 success: {res}")
                            except Exception as wh_err:
                                webhook_failed = True
                                logger.error(f"{name} 发送webhook失败: {wh_err}")
                 
        else:
            logger.warning(f"上传次数达到阈值: {name}")
            marked_videos = _mark_notified_exhausted(name, file_list, max_upload_limit)
            send_notification(
                title=f"biliup 上传达到重试上限告警: {name}",
                content=f"主播: {name}\nURL: {url}\n上传重试次数已达到阈值 ({upload_count}/{max_upload_limit})，已停止自动重试。",
                streamer_name=name,
                error_type="max_upload_limit_reached",
                on_failure=lambda vids=marked_videos: _unmark_notified_exhausted(name, vids),
            )

        if filelist:
            with _auto_repaired_lock:
                for item in filelist:
                    _auto_repaired_videos.discard(os.path.abspath(item.video))
            if not webhook_failed:
                resolved_name, _ = _resolve_streamer_entry(name, url)
                uploaded(resolved_name, stream_info.get('live_cover_path'), filelist)
            else:
                logger.warning(f"{name} webhook 未返回 success，保留本地文件以便后续处理")
    except Exception:
        logger.exception(f"上传错误: {name}")
    finally:
        # 上传结束
        # 有可能有两个同url的上传线程 保证计数正确
        should_dispatch_soft_followup = False
        with NamedLock(f'upload_count_{url}'):
            url_upload_count[url] = max(0, url_upload_count.get(url, 1) - 1)
            if url_upload_count[url] == 0 and _consume_pending_soft_upload(url):
                should_dispatch_soft_followup = True
        if should_dispatch_soft_followup:
            logger.info(f'{name} -> {url} 检测到上传期间到达的软水位事件，触发后续上传')
            event_manager.send_event(Event(UPLOAD, ({
                'name': name,
                'url': url,
                'disk_soft_triggered': True,
            },)))


def uploaded(name, live_cover_path, data: List):
    # data = file_list
    post_processor = config['streamers'].get(name, {}).get("postprocessor", None)
    if post_processor is None:
        # 删除封面
        if live_cover_path is not None:
            UploadBase.remove_file(live_cover_path)
        return UploadBase.remove_filelist(data)

    if len(post_processor) == 0:
        # 空列表显式表示不执行清理，保留本地文件
        return

    file_list = []
    for i in data:
        file_list.append(i.video)
        if i.danmaku is not None:
            file_list.append(i.danmaku)

    has_file_action = False
    for item in post_processor:
        if (
            (isinstance(item, str) and item == 'rm')
            or (isinstance(item, dict) and (item.get('rm') or item.get('mv') or item.get('run')))
        ):
            has_file_action = True
            break

    if not has_file_action:
        # 仅配置了 webhook 等非文件处置后处理时，沿用默认清理避免重复上传同一文件
        if live_cover_path is not None:
            UploadBase.remove_file(live_cover_path)
        return UploadBase.remove_filelist(data)

    for item in post_processor:
        if (  # 兼容新WEB字段
            isinstance(item, str)
            and item == 'rm'
        ) or (
            isinstance(item, dict)
            and item.get('rm')
        ):
            # 删除封面
            if live_cover_path is not None:
                UploadBase.remove_file(live_cover_path)
            UploadBase.remove_filelist(data)
            continue
        if not isinstance(item, dict):
            continue
        if item.get('mv'):
            new_file_list = []
            for file in file_list:
                path = Path(file)
                dest = Path(item['mv'])
                if not dest.is_dir():
                    dest.mkdir(parents=True, exist_ok=True)
                try:
                    moved = shutil.move(str(path), str(dest))
                except Exception as e:
                    logger.exception(e)
                    new_file_list.append(file)
                    continue
                moved_path = Path(moved)
                new_file_list.append(str(moved_path))
                logger.info(f"move to {moved_path.absolute()}")
            file_list = new_file_list
        if item.get('run'):
            try:
                process_output = subprocess.check_output(
                    item['run'], shell=True,
                    input=reduce(lambda x, y: x + str(Path(y).absolute()) + '\n', file_list, ''),
                    stderr=subprocess.STDOUT, text=True)
                logger.info(process_output.rstrip())
            except subprocess.CalledProcessError as e:
                logger.exception(e.output)
                continue
