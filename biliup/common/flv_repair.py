import itertools
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Sequence, Tuple, Union

logger = logging.getLogger('biliup')

REPAIR_TMP_ROOT = '.repair_tmp'
LOW_DISK_SAFETY_MARGIN_BYTES = 200 * 1024 * 1024  # 200 MiB 安全余量
DEFAULT_JUMP_THRESHOLD_MS = 1500
MIN_REPAIRED_SIZE_RATIO = 0.5
DEFAULT_REPAIR_TIMEOUT_SEC = 300

_TIMESTAMP_JUMP_CODE_RE = re.compile(
    r'(?:^|[\s{,"\'(])(?:(?:error\s*)?code["\']?\s*[:=]\s*)?21588(?=$|[\s},)"\':;，。])'
)
_PART_INDEX_RE = re.compile(r'(?:^|[\s"\'：:，,])(\d+)\s*[pP]\s*视频问题')


@dataclass
class RepairOutcome:
    status: str  # 'repaired' | 'insufficient_disk' | 'no_mesio' | 'repair_failed' | 'invalid_target'
    replaced_files: List[str] = field(default_factory=list)
    orig_size: int = 0
    free_bytes: int = 0
    required_bytes: int = 0
    reason: str = ''


def is_timestamp_jump_error(err: Union[Exception, str, None]) -> bool:
    """判断异常是否属于 B 站 21588 等视频时间戳跳变/需重压制错误。"""
    if err is None:
        return False
    err_str = str(err)
    if _TIMESTAMP_JUMP_CODE_RE.search(err_str):
        return True
    return '时间戳跳变' in err_str or '请检查文件并重新压制后再上传' in err_str


def parse_21588_part_index(err: Union[Exception, str, None], total_parts: int) -> Optional[int]:
    """从 B 站 21588 报错信息解析 0-based 分P索引；多P且无法精确定位时返回 None。"""
    if total_parts <= 0 or not is_timestamp_jump_error(err):
        return None
    err_str = str(err)
    match = _PART_INDEX_RE.search(err_str)
    if match:
        part_no = int(match.group(1))
        if 1 <= part_no <= total_parts:
            return part_no - 1
        return None
    if total_parts == 1:
        return 0
    return None


def scan_flv_timestamps(
    file_path: str,
    *,
    jump_threshold_ms: int = DEFAULT_JUMP_THRESHOLD_MS,
) -> dict:
    """纯只读扫描 FLV Tag 时间轴连续性与 EOF 完整性。"""
    file_size = os.path.getsize(file_path)
    result = {
        'valid_header': False,
        'eof_clean': False,
        'tags_count': 0,
        'audio_tags': 0,
        'video_tags': 0,
        'max_ts': 0,
        'jumps': [],
    }
    if file_size < 13:
        return result

    with open(file_path, 'rb') as f:
        header = f.read(13)
        if len(header) < 13 or header[:3] != b'FLV':
            return result
        result['valid_header'] = True
        prev_ts: Optional[int] = None
        tags_count = 0
        audio_tags = 0
        video_tags = 0
        max_ts = 0
        jumps: List[Tuple[int, int, int, int]] = []
        eof_clean = True

        while True:
            offset = f.tell()
            if offset >= file_size:
                break
            th = f.read(11)
            if len(th) < 11:
                eof_clean = False
                break
            tag_type = th[0] & 0x1F
            data_size = int.from_bytes(th[1:4], 'big')
            if offset + 11 + data_size + 4 > file_size:
                eof_clean = False
                break
            ts_raw = (th[7] << 24) | int.from_bytes(th[4:7], 'big')
            ts_ms = ts_raw - 0x100000000 if ts_raw >= 0x80000000 else ts_raw

            f.seek(data_size, os.SEEK_CUR)
            prev_sz = f.read(4)
            if len(prev_sz) < 4:
                eof_clean = False
                break

            if tag_type == 8:
                audio_tags += 1
            elif tag_type == 9:
                video_tags += 1

            if prev_ts is not None and abs(ts_ms - prev_ts) > jump_threshold_ms:
                jumps.append((tags_count, prev_ts, ts_ms, ts_ms - prev_ts))
            if ts_ms > max_ts:
                max_ts = ts_ms
            prev_ts = ts_ms
            tags_count += 1

        result.update(
            {
                'eof_clean': eof_clean,
                'tags_count': tags_count,
                'audio_tags': audio_tags,
                'video_tags': video_tags,
                'max_ts': max_ts,
                'jumps': jumps,
            }
        )
        return result


def recover_stale_repair_tmp(tmp_root: str = REPAIR_TMP_ROOT) -> None:
    """启动时清理上次异常退出遗留的临时修复目录（不动正式上传区原文件）。"""
    if not os.path.isdir(tmp_root):
        return
    try:
        shutil.rmtree(tmp_root, ignore_errors=True)
    except Exception:
        logger.debug(f'清理残留修复临时目录失败: {tmp_root}', exc_info=True)


def _natural_sort_key(path_str: str):
    parts = re.split(r'(\d+)', os.path.basename(path_str))
    return [int(p) if p.isdigit() else p.lower() for p in parts]


def _terminate_proc(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=2)
        except Exception:
            pass


def _sync_db_split_files(orig_path: str, new_paths: Sequence[str]) -> bool:
    """当 mesio 拆分出多段新文件名时，同步更新 DB FileList，确保跨模板名反查仍能识别。"""
    if not new_paths:
        return True
    from sqlalchemy import inspect as sa_inspect
    from biliup.database.db import SessionLocal
    from biliup.database.models import FileList

    orig_name = os.path.basename(orig_path)
    with SessionLocal() as db:
        if not sa_inspect(db.get_bind()).has_table(FileList.__tablename__):
            return True
        matched_rows = db.query(FileList).filter(FileList.file == orig_name).all()
        if not matched_rows:
            return True
        streamer_ids = {row.streamer_info_id for row in matched_rows}
        for row in matched_rows:
            db.delete(row)
        for sid in streamer_ids:
            for p in new_paths:
                db.add(FileList(file=os.path.basename(p), streamer_info_id=sid))
        db.commit()
    return True


def _allocate_sibling_paths(orig_path: str, count: int) -> List[str]:
    parent_dir = os.path.dirname(orig_path) or '.'
    orig_base = os.path.basename(orig_path)
    stem, ext = os.path.splitext(orig_base)
    allocated: List[str] = []
    allocated_set = set()
    seq = itertools.count(0)
    while len(allocated) < count:
        idx = next(seq)
        candidate_name = f'{stem}_repaired_p{idx:03d}{ext}'
        candidate_path = candidate_name if parent_dir == '.' else os.path.join(parent_dir, candidate_name)
        if candidate_path in allocated_set:
            continue
        if os.path.exists(candidate_path) or os.path.islink(candidate_path):
            continue
        allocated.append(candidate_path)
        allocated_set.add(candidate_path)
    return allocated


def _run_mesio_fix(
    mesio_bin: str,
    target_path: str,
    session_dir: str,
    *,
    timeout_sec: int,
    stop_event=None,
) -> Tuple[int, str]:
    from biliup.engine.download import _build_pdeathsig_preexec_fn

    cmd = [
        mesio_bin,
        '--fix',
        '--disable-log-file',
        '-o',
        session_dir,
        target_path,
    ]
    kwargs = {
        'stdin': subprocess.DEVNULL,
        'stdout': subprocess.PIPE,
        'stderr': subprocess.STDOUT,
        'text': True,
        'errors': 'replace',
    }
    preexec = _build_pdeathsig_preexec_fn()
    if preexec is not None:
        kwargs['preexec_fn'] = preexec

    deadline = time.monotonic() + max(10, int(timeout_sec))
    with subprocess.Popen(cmd, **kwargs) as proc:
        while proc.poll() is None:
            if stop_event is not None and stop_event.is_set():
                _terminate_proc(proc)
                return -1, '收到停机信号，中止 FLV 修复'
            if time.monotonic() >= deadline:
                _terminate_proc(proc)
                return -2, f'mesio --fix 执行超时 ({timeout_sec}s)'
            if stop_event is not None:
                stop_event.wait(0.2)
            else:
                time.sleep(0.2)
        output = proc.stdout.read() if proc.stdout is not None else ''
        return proc.returncode, output[-1200:]


def _validate_repaired_outputs(outputs: List[str], orig_size: int) -> Optional[str]:
    if not outputs:
        return 'mesio --fix 未产出任何 FLV 文件'
    total_size = 0
    for out_path in outputs:
        try:
            st_out = os.stat(out_path)
        except OSError as exc:
            return f'读取修复产物失败 ({out_path}): {exc}'
        if st_out.st_size <= 13:
            return f'修复产物为空或过小 ({out_path}: {st_out.st_size} bytes)'
        total_size += st_out.st_size

        scan = scan_flv_timestamps(out_path)
        if not scan['valid_header']:
            return f'修复产物缺少有效 FLV 文件头 ({os.path.basename(out_path)})'
        if not scan['eof_clean']:
            return f'修复产物尾部仍存在残缺 Tag ({os.path.basename(out_path)})'
        if scan['jumps']:
            return f'修复产物仍存在 {len(scan["jumps"])} 处时间戳跳变 ({os.path.basename(out_path)})'
        if scan['max_ts'] <= 0 or (scan['audio_tags'] + scan['video_tags']) <= 0:
            return f'修复产物缺少有效音视频帧 ({os.path.basename(out_path)})'

    if orig_size > 0 and total_size < int(orig_size * MIN_REPAIRED_SIZE_RATIO):
        return (
            f'修复产物总大小 ({total_size} bytes) 低于原文件 '
            f'{int(MIN_REPAIRED_SIZE_RATIO * 100)}% ({orig_size} bytes)'
        )
    return None


def repair_flv_with_mesio(
    target_path: str,
    *,
    disk_stop_threshold_gb: float = 0.0,
    mesio_path: Optional[str] = None,
    timeout_sec: int = DEFAULT_REPAIR_TIMEOUT_SEC,
    stop_event=None,
    tmp_root: str = REPAIR_TMP_ROOT,
) -> RepairOutcome:
    """在同分区隐藏目录运行 mesio --fix，通过硬门禁校验后原子替换回上传区。"""
    if not target_path or not os.path.isfile(target_path):
        return RepairOutcome(status='invalid_target', reason=f'目标文件不存在: {target_path}')
    if Path(target_path).suffix.lower() != '.flv':
        return RepairOutcome(status='invalid_target', reason=f'仅支持自动修复 FLV 文件: {target_path}')

    try:
        orig_stat = os.stat(target_path)
    except OSError as exc:
        return RepairOutcome(status='invalid_target', reason=f'读取原文件信息失败: {exc}')

    orig_size = orig_stat.st_size
    orig_atime_ns = orig_stat.st_atime_ns
    orig_mtime_ns = orig_stat.st_mtime_ns

    from biliup.engine.download import _resolve_mesio_binary

    mesio_bin = _resolve_mesio_binary(mesio_path)
    if not mesio_bin:
        return RepairOutcome(
            status='no_mesio',
            orig_size=orig_size,
            reason='未找到可用的 mesio 可执行文件，无法自动修复 FLV 时间轴',
        )

    target_dir = os.path.dirname(os.path.abspath(target_path)) or os.getcwd()
    try:
        free_bytes = shutil.disk_usage(target_dir).free
    except OSError as exc:
        return RepairOutcome(
            status='repair_failed',
            orig_size=orig_size,
            reason=f'检测磁盘剩余空间失败: {exc}',
        )

    try:
        stop_gb = max(0.0, float(disk_stop_threshold_gb or 0.0))
    except (ValueError, TypeError):
        stop_gb = 0.0
    hard_bytes = int(stop_gb * (1024 ** 3))
    required_bytes = orig_size + max(hard_bytes, LOW_DISK_SAFETY_MARGIN_BYTES)
    if free_bytes < required_bytes:
        return RepairOutcome(
            status='insufficient_disk',
            orig_size=orig_size,
            free_bytes=free_bytes,
            required_bytes=required_bytes,
            reason=(
                f'磁盘剩余空间 ({free_bytes / (1024 ** 3):.2f} GiB) 低于修复所需安全空间 '
                f'({required_bytes / (1024 ** 3):.2f} GiB)'
            ),
        )

    session_dir = os.path.join(tmp_root, uuid.uuid4().hex)
    try:
        os.makedirs(session_dir, exist_ok=True)
        rc, tail = _run_mesio_fix(
            mesio_bin,
            target_path,
            session_dir,
            timeout_sec=timeout_sec,
            stop_event=stop_event,
        )
        if rc != 0:
            return RepairOutcome(
                status='repair_failed',
                orig_size=orig_size,
                free_bytes=free_bytes,
                required_bytes=required_bytes,
                reason=f'mesio --fix 失败 (rc={rc}): {tail}',
            )

        outputs = sorted(
            (
                os.path.join(session_dir, name)
                for name in os.listdir(session_dir)
                if name.lower().endswith('.flv') and os.path.isfile(os.path.join(session_dir, name))
            ),
            key=_natural_sort_key,
        )
        gate_err = _validate_repaired_outputs(outputs, orig_size)
        if gate_err is not None:
            return RepairOutcome(
                status='repair_failed',
                orig_size=orig_size,
                free_bytes=free_bytes,
                required_bytes=required_bytes,
                reason=gate_err,
            )

        if len(outputs) == 1:
            fixed_file = outputs[0]
            try:
                shutil.copymode(target_path, fixed_file)
            except OSError:
                pass
            try:
                os.utime(fixed_file, ns=(orig_atime_ns, orig_mtime_ns))
            except OSError:
                pass
            os.replace(fixed_file, target_path)
            return RepairOutcome(
                status='repaired',
                replaced_files=[target_path],
                orig_size=orig_size,
                free_bytes=free_bytes,
                required_bytes=required_bytes,
                reason='单分段无损修复并原子替换成功',
            )

        dest_paths = _allocate_sibling_paths(target_path, len(outputs))
        moved_paths: List[str] = []
        try:
            for idx, (src_out, dst_out) in enumerate(zip(outputs, dest_paths)):
                try:
                    shutil.copymode(target_path, src_out)
                except OSError:
                    pass
                try:
                    os.utime(src_out, ns=(orig_atime_ns, orig_mtime_ns + idx * 1_000_000))
                except OSError:
                    pass
                os.replace(src_out, dst_out)
                moved_paths.append(dst_out)
        except Exception as exc:
            for rollback_path in moved_paths:
                try:
                    if os.path.exists(rollback_path):
                        os.remove(rollback_path)
                except OSError:
                    pass
            return RepairOutcome(
                status='repair_failed',
                orig_size=orig_size,
                free_bytes=free_bytes,
                required_bytes=required_bytes,
                reason=f'写回多段修复文件失败（已回滚，原文件未修改）: {exc}',
            )

        orig_backup = os.path.join(session_dir, '.orig_backup.flv')
        try:
            os.replace(target_path, orig_backup)
        except Exception as exc:
            for rollback_path in moved_paths:
                try:
                    if os.path.exists(rollback_path):
                        os.remove(rollback_path)
                except OSError:
                    pass
            return RepairOutcome(
                status='repair_failed',
                orig_size=orig_size,
                free_bytes=free_bytes,
                required_bytes=required_bytes,
                reason=f'移除被拆分的原损坏文件失败（已回滚，原文件保留）: {exc}',
            )

        try:
            _sync_db_split_files(target_path, moved_paths)
        except Exception as exc:
            try:
                os.replace(orig_backup, target_path)
            except Exception:
                logger.warning(f'回滚原损坏文件失败: {target_path}', exc_info=True)
            for rollback_path in moved_paths:
                try:
                    if os.path.exists(rollback_path):
                        os.remove(rollback_path)
                except OSError:
                    pass
            return RepairOutcome(
                status='repair_failed',
                orig_size=orig_size,
                free_bytes=free_bytes,
                required_bytes=required_bytes,
                reason=f'登记多段修复文件到数据库失败（已回滚并保留原文件）: {exc}',
            )

        orig_xml = os.path.splitext(target_path)[0] + '.xml'
        if os.path.isfile(orig_xml):
            first_xml = os.path.splitext(moved_paths[0])[0] + '.xml'
            if not os.path.exists(first_xml):
                try:
                    os.replace(orig_xml, first_xml)
                except OSError:
                    pass
        return RepairOutcome(
            status='repaired',
            replaced_files=moved_paths,
            orig_size=orig_size,
            free_bytes=free_bytes,
            required_bytes=required_bytes,
            reason=f'多段无损修复并替换成功（共 {len(moved_paths)} 段）',
        )
    except Exception as exc:
        return RepairOutcome(
            status='repair_failed',
            orig_size=orig_size,
            free_bytes=free_bytes,
            required_bytes=required_bytes,
            reason=f'FLV 修复过程异常: {exc}',
        )
    finally:
        shutil.rmtree(session_dir, ignore_errors=True)
        try:
            os.rmdir(tmp_root)
        except OSError:
            pass
