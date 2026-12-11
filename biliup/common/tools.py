import ctypes
import logging
import os
import platform
import signal
import subprocess
import sys
import threading
from typing import Optional

logger = logging.getLogger('biliup')

_PR_SET_PDEATHSIG = 1


def _build_pdeathsig_preexec_fn(sig: int = signal.SIGTERM):
    """Linux 下构建子进程 PR_SET_PDEATHSIG preexec_fn；非 Linux 安全返回 None。

    设计权衡说明：
    1. 仅用于与调用线程同生命周期的录播子进程（ffmpeg / streamlink / mesio / ytarchive），
       区别于 `youtube_tools.py` 中跨任务存活的托管后台服务进程。
    2. 相比引入跨平台独立原生 launcher，这里采用极简 `preexec_fn`：所有 `ctypes.CDLL` 符号解析
       和 `parent_pid` 捕获均在 `fork()` 前完成，`_preexec()` 内部仅调用 `prctl` 与 `getppid`/`kill`，
       绝不执行日志写入、I/O 或获取任何 Python 锁，以规避多线程 `fork()` 死锁风险。
    3. 因 `fork()` 后不可安全写日志或抛异常上报，`prctl` 的返回值无法在子进程钩子内记录日志。
    """
    if not sys.platform.startswith('linux'):
        return None
    try:
        libc = ctypes.CDLL(None)
        prctl = libc.prctl
        prctl.argtypes = (
            ctypes.c_int,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
        )
        prctl.restype = ctypes.c_int
    except Exception:
        return None

    parent_pid = os.getpid()
    target_sig = int(sig)

    def _preexec() -> None:
        # 严格禁止在 fork 后的 preexec_fn 中写日志或获取锁，避免多线程 fork 死锁
        prctl(_PR_SET_PDEATHSIG, target_sig, 0, 0, 0)
        if os.getppid() != parent_pid:
            os.kill(os.getpid(), target_sig)

    return _preexec


class NamedLock:
    """
    简单实现的命名锁
    """
    from _thread import LockType
    _meta_lock = threading.Lock()
    _lock_dict = {}

    def __new__(cls, name) -> LockType:
        with cls._meta_lock:
            lock = cls._lock_dict.get(name)
            if lock is None:
                lock = threading.Lock()
                cls._lock_dict[name] = lock
            return lock


def silence_event_loop_closed(func):
    from functools import wraps

    @wraps(func)
    def wrapper(self, *args, **kwargs):
        try:
            return func(self, *args, **kwargs)
        except RuntimeError as e:
            if str(e) != 'Event loop is closed':
                raise

    return wrapper


def get_file_birth_timestamp(file: str, stat_result=None) -> Optional[float]:
    """
    跨平台获取文件真实创建时间（birth time）
    如平台或文件系统不支持则返回 None
    """
    if stat_result is None:
        stat_result = os.stat(file)

    if hasattr(stat_result, "st_birthtime"):
        return stat_result.st_birthtime

    if platform.system() == 'Windows' and sys.version_info < (3, 12):
        return stat_result.st_ctime

    if platform.system() == 'Linux':
        try:
            birth_time = float(
                subprocess.check_output(
                    ["stat", "-c", "%W", "--", file],
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                ).decode('utf8')
            )
            if birth_time > 0:
                return birth_time
        except Exception:
            pass

    return None


def get_file_create_timestamp(file: str) -> float:
    """
    跨平台获取文件创建时间
    如无法获取则返回修改时间
    """
    stat_result = os.stat(file)
    birth_ts = get_file_birth_timestamp(file, stat_result=stat_result)
    if birth_ts is not None:
        return birth_ts
    return stat_result.st_mtime


def processor(processors, data):
    for process in processors:
        if process.get('run'):
            try:
                process_output = subprocess.check_output(
                    process['run'], shell=True,
                    input=data,
                    stderr=subprocess.STDOUT, text=True)
                logger.info(process_output.rstrip())
            except subprocess.CalledProcessError as e:
                logger.exception(e.output)
                continue
