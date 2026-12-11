import asyncio
import errno
import logging
import signal
from signal import SIGTERM
import sys
import os
import time
import atexit

import psutil

logger = logging.getLogger('biliup')


def _is_biliup_cmdline(proc_name: str, cmdline) -> bool:
    if proc_name in {'biliup', 'biliup.exe'}:
        return True
    tokens = [str(arg).strip().lower() for arg in (cmdline or []) if str(arg).strip()]
    if not tokens:
        return False
    executable = os.path.basename(tokens[0])
    if executable in {'biliup', 'biliup.exe'}:
        return True
    if 'python' in executable or 'pypy' in executable:
        for idx in range(1, len(tokens)):
            token = tokens[idx]
            if token == '--':
                if idx + 1 >= len(tokens):
                    return False
                target = tokens[idx + 1]
                script_base = os.path.basename(target)
                norm_token = target.replace('\\', '/')
                return (
                    script_base in {'biliup', 'biliup.exe'}
                    or norm_token.endswith('/biliup/__main__.py')
                    or norm_token == 'biliup/__main__.py'
                )
            if token in {'-', '-c', '--command'}:
                return False
            if token.startswith('-') and not token.startswith('--') and not token.startswith(('-w', '-x')):
                if 'c' in token[1:]:
                    return False
                if token == '-m' and idx + 1 < len(tokens):
                    return tokens[idx + 1] in {'biliup', 'biliup.__main__'}
                if token.startswith('-m') and len(token) > 2:
                    return token[2:] in {'biliup', 'biliup.__main__'}
                continue
            if not token.startswith('-'):
                if idx > 1 and tokens[idx - 1] in {'-w', '-x', '--check-hash-based-pycs'}:
                    continue
                script_base = os.path.basename(token)
                norm_token = token.replace('\\', '/')
                if (
                    script_base in {'biliup', 'biliup.exe'}
                    or norm_token.endswith('/biliup/__main__.py')
                    or norm_token == 'biliup/__main__.py'
                ):
                    return True
                return False
    return False


def _inspect_biliup_pid(pid: int):
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or not psutil.pid_exists(pid):
        return False
    try:
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return False
        proc_name = (proc.name() or '').lower()
        cmdline = proc.cmdline() or []
        return _is_biliup_cmdline(proc_name, cmdline)
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return None
    except psutil.Error:
        return False


def _is_live_biliup_pid(pid: int) -> bool:
    return _inspect_biliup_pid(pid) is not False


def _safe_flush_stdio():
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        try:
            stream.flush()
        except (OSError, ValueError):
            pass


# python模拟linux的守护进程
class Daemon(object):
    def __init__(self, pidfile, fn, change_currentdirectory=False, stdin='/dev/null', stdout='/dev/null',
                 stderr='/dev/null'):
        # 需要获取调试信息，改为stdin='/dev/stdin', stdout='/dev/stdout', stderr='/dev/stderr'，以root身份运行。
        self.stdin = stdin
        self.stdout = stdout
        self.stderr = stderr
        self.pidfile = pidfile
        self.fn = fn
        self.cd = change_currentdirectory

    def _daemonize(self):
        _safe_flush_stdio()
        try:
            pid = os.fork()  # 第一次fork，生成子进程，脱离父进程
            if pid > 0:
                os._exit(0)  # 退出主进程（避免触发 atexit/GC 关闭子进程共享的资源）
        except OSError as e:
            sys.stderr.write('fork #1 failed: %d (%s)\n' % (e.errno, e.strerror))
            sys.exit(1)

        if self.cd:
            os.chdir("/")  # 修改工作目录
        os.setsid()  # 设置新的会话连接
        os.umask(0)  # 重新设置文件创建权限

        try:
            pid = os.fork()  # 第二次fork，禁止进程打开终端
            if pid > 0:
                os._exit(0)
        except OSError as e:
            sys.stderr.write('fork #2 failed: %d (%s)\n' % (e.errno, e.strerror))
            sys.exit(1)

        # 重定向文件描述符
        _safe_flush_stdio()
        # with open(self.stdin, 'r') as si, open(self.stdout, 'a+') as so, open(self.stderr, 'ab+', 0) as se:
        si = open(self.stdin, 'r')
        so = open(self.stdout, 'a+')
        se = open(self.stderr, 'ab+', 0)
        os.dup2(si.fileno(), sys.stdin.fileno())
        os.dup2(so.fileno(), sys.stdout.fileno())
        os.dup2(se.fileno(), sys.stderr.fileno())

        # 注册退出函数，根据文件pid判断是否存在进程
        atexit.register(self.delpid)
        pid = str(os.getpid())
        with open(self.pidfile, 'w+') as f:
            f.write('%s\n' % pid)
            # file(self.pidfile, 'w+').write('%s\n' % pid)

    def delpid(self):
        try:
            os.remove(self.pidfile)
        except FileNotFoundError:
            pass
        # logger.debug('进程结束')

    def start(self):
        # 检查pid文件是否存在以探测是否存在进程
        # logger.debug('准备启动进程')
        try:
            with open(self.pidfile, 'r') as pf:
                pid = int(pf.read().strip())
        except (IOError, ValueError):
            pid = None
            if os.path.exists(self.pidfile):
                self.delpid()

        if pid is not None:
            if _is_live_biliup_pid(pid):
                message = 'pidfile %s already exist. Daemon already running!\n'
                sys.stderr.write(message % self.pidfile)
                sys.exit(1)
            logger.warning(f'检测到陈旧或非 biliup 的 PID 文件 {self.pidfile} (pid={pid})，自动清理后继续启动')
            self.delpid()

        # 启动监控
        self._daemonize()
        self._run()

    def stop(self):
        # 从pid文件中获取pid
        try:
            with open(self.pidfile, 'r') as pf:
                pid = int(pf.read().strip())
        except (IOError, ValueError):
            pid = None

        if not pid or pid <= 0:  # 重启不报错
            if pid is not None and pid <= 0:
                self.delpid()
            message = 'pidfile %s does not exist. Daemon not running!\n'
            sys.stderr.write(message % self.pidfile)
            return

        pid_status = _inspect_biliup_pid(pid)
        if pid_status is False:
            logger.warning(f'检测到陈旧或非 biliup 的 PID 文件 {self.pidfile} (pid={pid})，自动清理后退出')
            self.delpid()
            return
        if pid_status is None:
            logger.error(f'权限不足，无法校验 PID {pid} 身份，保留 PID 文件 {self.pidfile} 并放弃停止')
            sys.exit(1)

        # 杀进程：仅发送一次 SIGTERM，随后轮询进程退出状态，避免每 0.1s 重复发送信号打断优雅清理
        deadline = time.monotonic() + 10.0
        try:
            os.killpg(os.getpgid(pid), SIGTERM)
            while True:
                try:
                    os.kill(pid, 0)
                except OSError as probe_err:
                    if isinstance(probe_err, ProcessLookupError) or probe_err.errno == errno.ESRCH:
                        self.delpid()
                        break
                    if probe_err.errno != errno.EPERM:
                        raise
                if not _is_live_biliup_pid(pid):
                    self.delpid()
                    break
                if time.monotonic() >= deadline:
                    logger.warning(f'停止守护进程超时 (pid={pid})，尝试强制终止')
                    sigkill = getattr(signal, 'SIGKILL', None)
                    if sigkill is not None:
                        kill_esrch = False
                        try:
                            os.killpg(os.getpgid(pid), sigkill)
                        except OSError as kill_err:
                            if kill_err.errno != errno.ESRCH:
                                raise
                            kill_esrch = True
                        if not kill_esrch:
                            confirmed_dead = False
                            kill_deadline = time.monotonic() + 2.0
                            while True:
                                try:
                                    os.kill(pid, 0)
                                except OSError as probe_err:
                                    if isinstance(probe_err, ProcessLookupError) or probe_err.errno == errno.ESRCH:
                                        confirmed_dead = True
                                        break
                                if not _is_live_biliup_pid(pid):
                                    confirmed_dead = True
                                    break
                                if time.monotonic() >= kill_deadline:
                                    break
                                time.sleep(0.1)
                            if not confirmed_dead:
                                logger.error(f'守护进程 (pid={pid}) 在 SIGKILL 后 2 秒内仍未退出，保留 PID 文件 {self.pidfile}')
                                sys.exit(1)
                    self.delpid()
                    break
                time.sleep(0.1)
                # os.system('hadoop-daemon.sh stop datanode')
                # os.system('hadoop-daemon.sh stop tasktracker')
                # os.remove(self.pidfile)
        except OSError as err:
            if err.errno == errno.ESRCH:
                self.delpid()
            else:
                print(str(err))
                sys.exit(1)

    def restart(self):
        self.stop()
        self.start()

    def _run(self):
        """ run your fun"""
        asyncio.run(self.fn())
