import contextvars
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional

import logging

logger = logging.getLogger('biliup')

from sqlalchemy import select, desc, delete
from sqlalchemy.orm import sessionmaker, scoped_session, Session
from alembic import command, config

from .models import (
    DB_PATH,
    engine,
    BaseModel,
    StreamerInfo,
    FileList,
)

SessionLocal = sessionmaker(bind=engine, autocommit=False)
# 使用 Context ID 区分会话
# Session = scoped_session(session_factory, scopefunc=lambda: id(contextvars.copy_context()))


def struct_time_to_datetime(date: time.struct_time):
    return datetime.fromtimestamp(time.mktime(date))


def datetime_to_struct_time(date: datetime):
    return time.localtime(date.timestamp())


def init(no_http, from_config):
    """初始化数据库"""
    first_run = not Path.cwd().joinpath("data/data.sqlite3").exists()
    if no_http and not first_run and from_config:
        import sqlite3
        engine.dispose()
        conn = sqlite3.connect(DB_PATH)
        try:
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            busy = row[0] if row else 0
            mode_row = conn.execute("PRAGMA journal_mode=DELETE").fetchone()
            journal_mode = str(mode_row[0]).lower() if mode_row else ""
        finally:
            conn.close()
        wal_path = f'{DB_PATH}-wal'
        if busy != 0 or journal_mode != 'delete' or os.path.exists(wal_path):
            msg = (
                f"无法安全备份旧数据库 {DB_PATH}：WAL checkpoint 未完成 "
                f"(busy={busy}, journal_mode={journal_mode!r})，请先关闭占用数据库的进程后重试"
            )
            print(msg)
            raise RuntimeError(msg)
        new_name = f'{DB_PATH}.backup'
        if os.path.exists(new_name):
            os.remove(new_name)
        os.rename(DB_PATH, new_name)
        print(f"旧数据库已备份为: {new_name}")  # 在logger加载配置之前执行，只能使用print
    BaseModel.metadata.create_all(engine)  # 创建所有表
    migrate_via_alembic()
    return first_run or no_http


def get_stream_info(db: Session, name: str) -> dict:
    """根据 streamer 获取下载信息, 若不存在则返回空字典"""
    res = db.execute(
        select(StreamerInfo).
        filter_by(name=name).
        order_by(desc(StreamerInfo.id))
    ).first()
    if res:
        res = res._asdict()['StreamerInfo'].as_dict()
        # print(res['StreamerInfo'].as_dict())
        res["date"] = datetime_to_struct_time(res["date"])
        return res
    return {}


def get_stream_info_by_filename(db: Session, filename: str, streamer_name: Optional[str] = None) -> dict:
    """通过文件名获取下载信息, 若不存在则返回空字典"""
    try:
        base_name = os.path.basename(filename) if filename else ''
        exact_candidates = [filename] if filename == base_name else [filename, base_name]
        stmt = (
            select(FileList)
            .join(FileList.streamerinfo)
            .where(FileList.file.in_(exact_candidates))
        )
        if streamer_name:
            stmt = stmt.where(StreamerInfo.name == streamer_name)
        stmt = stmt.order_by(desc(FileList.id))
        file_row = db.execute(stmt).scalars().first()

        if file_row is None and base_name:
            stem_input = base_name[:-5] if base_name.endswith('.part') else base_name
            target_stem = Path(stem_input).stem
            if target_stem:
                escaped_stem = (
                    target_stem.replace('\\', '\\\\')
                    .replace('%', '\\%')
                    .replace('_', '\\_')
                )
                stem_stmt = (
                    select(FileList)
                    .join(FileList.streamerinfo)
                    .where(FileList.file.like(f"%{escaped_stem}.%", escape="\\"))
                )
                if streamer_name:
                    stem_stmt = stem_stmt.where(StreamerInfo.name == streamer_name)
                stem_stmt = stem_stmt.order_by(desc(FileList.id))
                for candidate in db.execute(stem_stmt).scalars():
                    cand_base = os.path.basename(candidate.file or '')
                    cand_name = cand_base[:-5] if cand_base.endswith('.part') else cand_base
                    if Path(cand_name).stem == target_stem:
                        file_row = candidate
                        break

        if file_row is None:
            return {}
        stream_info_dict = file_row.streamerinfo.as_dict()
    except Exception as e:
        logger.warning(f"按文件名查询录播元数据失败 ({filename}): {e}")
        return {}
    stream_info_dict = {key: value for key, value in stream_info_dict.items() if value}  # 清除字典中的空元素
    if "date" in stream_info_dict and stream_info_dict["date"] is not None:
        stream_info_dict["date"] = datetime_to_struct_time(stream_info_dict["date"])  # 将开播时间转回 struct_time 类型
    return stream_info_dict


def add_stream_info(db: Session, name: str, url: str, date: time.struct_time) -> int:
    """添加下载信息, 返回所添加行的 id """
    streamerinfo = StreamerInfo(
        name=name,
        url=url,
        date=struct_time_to_datetime(date),
        title="",
        live_cover_path="",
    )
    db.add(streamerinfo)
    db.commit()
    return streamerinfo.id


def delete_stream_info(db: Session, name: str) -> int:
    """根据 streamer 删除下载信息, 返回删除的行数, 若不存在则返回 0 """
    target_ids = select(StreamerInfo.id).where(StreamerInfo.name == name)
    db.execute(delete(FileList).where(FileList.streamer_info_id.in_(target_ids)))
    result = db.execute(delete(StreamerInfo).where(StreamerInfo.name == name))
    db.commit()
    return result.rowcount


def delete_stream_info_by_date(db: Session, name: str, date: time.struct_time) -> int:
    """根据 streamer 和开播时间删除下载信息, 返回删除的行数, 若不存在则返回 0 """
    start_datetime = struct_time_to_datetime(date)
    date_cond = (
        (StreamerInfo.name == name),
        StreamerInfo.date.between(
            start_datetime - timedelta(minutes=1),
            start_datetime + timedelta(minutes=1)),
    )
    target_ids = select(StreamerInfo.id).where(*date_cond)
    db.execute(delete(FileList).where(FileList.streamer_info_id.in_(target_ids)))
    result = db.execute(delete(StreamerInfo).where(*date_cond))
    db.commit()
    return result.rowcount


def update_cover_path(db: Session, database_row_id: int, live_cover_path: str):
    """更新封面存储路径"""
    if not live_cover_path:
        live_cover_path = ""
    streamerinfo = db.scalar(select(StreamerInfo).where(StreamerInfo.id == database_row_id))
    if streamerinfo is None:
        logger.warning(f"update_cover_path: 未找到 StreamerInfo(id={database_row_id})")
        return
    streamerinfo.live_cover_path = live_cover_path
    db.commit()


def update_room_title(db: Session, database_row_id: int, title: str):
    """更新直播标题"""
    if not title:
        title = ""
    streamerinfo = db.get(StreamerInfo, database_row_id)
    if streamerinfo is None:
        logger.warning(f"update_room_title: 未找到 StreamerInfo(id={database_row_id})")
        return
    streamerinfo.title = title
    db.commit()


def update_file_list(db: Session, database_row_id: int, file_name: str) -> int:
    """向视频文件列表中添加文件名"""
    streamer_info = db.get(StreamerInfo, database_row_id)
    if streamer_info is None:
        logger.warning(f"update_file_list: 未找到 StreamerInfo(id={database_row_id})，跳过登记 {file_name}")
        return 0
    file_list = FileList(file=file_name, streamer_info_id=streamer_info.id)
    db.add(file_list)
    db.commit()
    return file_list.id


# def delete_file_list(db: Session, database_row_id: int, file_name: str) -> int:
#     """从视频文件列表中删除指定的文件名，返回删除的行数，若不存在则返回 0"""
#     # 查询数据库以获取对应的streamer_info
#     streamer_info = db.get(StreamerInfo, database_row_id)
#     if not streamer_info:
#         return 0
#     stmt = delete(FileList).where(
#         (FileList.file == file_name),
#         (FileList.streamer_info_id == streamer_info.id)
#     )
#     result = db.execute(stmt)
#     db.commit()
#     return result.rowcount


def get_file_list(db: Session, database_row_id: int) -> List[str]:
    """获取视频文件列表"""
    streamer_info = db.get(StreamerInfo, database_row_id)
    if streamer_info is None:
        return []
    return [file.file for file in streamer_info.filelist]


def migrate_via_alembic():
    """ 自动迁移，通过 alembic 实现 """
    def process_revision_directives(context, revision, directives):
        """ 如果无改变，不生成迁移脚本 """
        script = directives[0]
        if script.upgrade_ops.is_empty():
            directives[:] = []
    alembic_cfg = config.Config()
    # 获取脚本路径
    script_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "migration")
    pkg_versions_path = os.path.join(script_path, 'versions')
    versions_scripts_path = pkg_versions_path
    use_fallback = False
    try:
        os.makedirs(versions_scripts_path, 0o700, exist_ok=True)
        probe_path = os.path.join(versions_scripts_path, f'.write_probe_{os.getpid()}')
        with open(probe_path, 'wb'):
            pass
        os.remove(probe_path)
    except OSError:
        use_fallback = True
    if use_fallback:
        versions_scripts_path = os.path.abspath(os.path.join('.', 'data', 'migration_versions'))
        os.makedirs(versions_scripts_path, 0o700, exist_ok=True)
        version_locs = [versions_scripts_path]
        if os.path.isdir(pkg_versions_path):
            version_locs.append(pkg_versions_path)
        alembic_cfg.set_main_option('path_separator', 'os')
        alembic_cfg.set_main_option('version_locations', os.pathsep.join(version_locs))
    alembic_cfg.set_main_option('script_location', script_path)
    command.stamp(alembic_cfg, 'head', purge=True)  # 将当前标记为最新版
    revision_kwargs = {
        'autogenerate': True,
        'process_revision_directives': process_revision_directives,
    }
    if use_fallback:
        revision_kwargs['version_path'] = versions_scripts_path
    scripts = command.revision(  # 自动生成迁移脚本
        alembic_cfg,
        **revision_kwargs,
    )
    if not scripts:
        print("数据库已是最新版本")
        return
    command.upgrade(alembic_cfg, 'head')
    print("检测到旧版数据库，已完成自动迁移")


def backup(db: Session):
    """备份数据库"""
    pass
