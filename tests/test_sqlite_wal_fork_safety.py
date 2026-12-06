import os
import signal
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import biliup.__main__ as main_mod
import biliup.common.Daemon as daemon_mod
import biliup.database.db as db_mod
import biliup.database.models as models_mod


class TestSqliteWalForkSafety(unittest.TestCase):
    def test_arg_parser_disposes_engine_before_daemon_start(self):
        call_order = []

        @contextmanager
        def _fake_session_local():
            call_order.append('session_enter')
            yield MagicMock()
            call_order.append('session_exit')

        def _fake_init(no_http, from_config):
            call_order.append('db_init')
            return False

        def _fake_load_from_db(db):
            call_order.append('load_from_db')

        def _fake_dispose():
            call_order.append('engine_dispose')

        def _fake_daemon_start(self):
            call_order.append('daemon_start')

        with patch.object(sys, 'argv', ['biliup', 'start']), \
                patch.object(main_mod.platform, 'system', return_value='Linux'), \
                patch.object(db_mod, 'SessionLocal', side_effect=_fake_session_local), \
                patch.object(db_mod, 'init', side_effect=_fake_init), \
                patch.object(models_mod.engine, 'dispose', side_effect=_fake_dispose), \
                patch.object(main_mod.config, 'load', side_effect=FileNotFoundError), \
                patch.object(main_mod.config, 'load_from_db', side_effect=_fake_load_from_db), \
                patch.object(main_mod.logging.config, 'dictConfig'), \
                patch.object(main_mod.Daemon, 'start', new=_fake_daemon_start):
            main_mod.arg_parser()

        self.assertIn('engine_dispose', call_order)
        self.assertIn('daemon_start', call_order)
        self.assertLess(call_order.index('session_exit'), call_order.index('engine_dispose'))
        self.assertLess(call_order.index('engine_dispose'), call_order.index('daemon_start'))

    def test_arg_parser_disposes_engine_even_when_load_from_db_fails(self):
        disposed = []

        @contextmanager
        def _fake_session_local():
            yield MagicMock()

        with patch.object(sys, 'argv', ['biliup', 'start']), \
                patch.object(main_mod.platform, 'system', return_value='Linux'), \
                patch.object(db_mod, 'SessionLocal', side_effect=_fake_session_local), \
                patch.object(db_mod, 'init', return_value=False), \
                patch.object(models_mod.engine, 'dispose', side_effect=lambda: disposed.append(True)), \
                patch.object(main_mod.config, 'load', side_effect=FileNotFoundError), \
                patch.object(main_mod.config, 'load_from_db', side_effect=RuntimeError('boom')):
            with self.assertRaisesRegex(RuntimeError, 'boom'):
                main_mod.arg_parser()

        self.assertEqual(disposed, [True])

        # 当启动异常与 engine.dispose() 同时失败时，不应覆盖原始启动异常
        with patch.object(sys, 'argv', ['biliup', 'start']), \
                patch.object(main_mod.platform, 'system', return_value='Linux'), \
                patch.object(db_mod, 'SessionLocal', side_effect=_fake_session_local), \
                patch.object(db_mod, 'init', return_value=False), \
                patch.object(models_mod.engine, 'dispose', side_effect=OSError('dispose failed')), \
                patch.object(main_mod.config, 'load', side_effect=FileNotFoundError), \
                patch.object(main_mod.config, 'load_from_db', side_effect=RuntimeError('original boom')):
            with self.assertLogs('biliup', level='WARNING') as warn_logs:
                with self.assertRaisesRegex(RuntimeError, 'original boom'):
                    main_mod.arg_parser()
        self.assertTrue(any('dispose failed' in msg for msg in warn_logs.output))

    def test_daemonize_parent_and_intermediate_child_use_os_exit(self):
        d = daemon_mod.Daemon('watch_test.pid', lambda: None)

        class _ParentExited(BaseException):
            def __init__(self, code):
                self.code = code

        def _fake_os_exit(code):
            raise _ParentExited(code)

        # 第一次 fork 返回 > 0（父进程）应调用 os._exit(0)，不调用 sys.exit
        with patch.object(daemon_mod.os, 'fork', create=True, return_value=12345), \
                patch.object(daemon_mod.os, '_exit', side_effect=_fake_os_exit) as mock_os_exit, \
                patch.object(daemon_mod.sys, 'exit') as mock_sys_exit:
            with self.assertRaises(_ParentExited) as ctx:
                d._daemonize()
        self.assertEqual(ctx.exception.code, 0)
        mock_os_exit.assert_called_once_with(0)
        mock_sys_exit.assert_not_called()

        # 第二次 fork 返回 > 0（中间子进程）也应调用 os._exit(0)
        with patch.object(daemon_mod.os, 'fork', create=True, side_effect=[0, 23456]), \
                patch.object(daemon_mod.os, 'setsid', create=True), \
                patch.object(daemon_mod.os, 'umask', create=True), \
                patch.object(daemon_mod.os, '_exit', side_effect=_fake_os_exit) as mock_os_exit2, \
                patch.object(daemon_mod.sys, 'exit') as mock_sys_exit2:
            with self.assertRaises(_ParentExited) as ctx2:
                d._daemonize()
        self.assertEqual(ctx2.exception.code, 0)
        mock_os_exit2.assert_called_once_with(0)
        mock_sys_exit2.assert_not_called()

    def test_daemonize_ignores_broken_pipe_on_stdio_flush(self):
        d = daemon_mod.Daemon('watch_test.pid', lambda: None)

        class _ParentExited(BaseException):
            def __init__(self, code):
                self.code = code

        broken_stream = MagicMock()
        broken_stream.flush.side_effect = BrokenPipeError('Broken pipe')

        with patch.object(daemon_mod.sys, 'stdout', broken_stream), \
                patch.object(daemon_mod.sys, 'stderr', broken_stream), \
                patch.object(daemon_mod.os, 'fork', create=True, return_value=9999), \
                patch.object(daemon_mod.os, '_exit', side_effect=lambda code: (_ for _ in ()).throw(_ParentExited(code))):
            with self.assertRaises(_ParentExited) as ctx:
                d._daemonize()
        self.assertEqual(ctx.exception.code, 0)

    def test_fork_hooks_registration_and_error_logging(self):
        with patch.object(models_mod.os, 'register_at_fork', create=True) as mock_register:
            models_mod._register_sqlite_fork_hooks()
        mock_register.assert_called_once_with(
            before=models_mod._dispose_engine_before_fork,
            after_in_child=models_mod._dispose_engine_after_fork_in_child,
        )

        with patch.object(models_mod.engine, 'dispose') as mock_dispose:
            models_mod._dispose_engine_before_fork()
            models_mod._dispose_engine_after_fork_in_child()
        self.assertEqual(mock_dispose.call_count, 2)
        self.assertEqual(mock_dispose.call_args_list[0].kwargs, {})
        self.assertEqual(mock_dispose.call_args_list[1].kwargs, {'close': False})

        # before hook 异常应记录 warning 且不阻断 fork；after_in_child 异常不阻断 fork
        with patch.object(models_mod.engine, 'dispose', side_effect=RuntimeError('dispose boom')):
            with self.assertLogs('biliup', level='WARNING') as warn_logs:
                models_mod._dispose_engine_before_fork()
            self.assertTrue(any('dispose boom' in msg for msg in warn_logs.output))
            models_mod._dispose_engine_after_fork_in_child()

    @unittest.skipUnless(hasattr(os, 'fork'), 'POSIX os.fork required')
    def test_wal_concurrent_access_survives_fork_via_registered_hooks(self):
        from sqlalchemy import create_engine, text
        from sqlalchemy.orm import sessionmaker

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, 'wal_fork.sqlite3')
            eng = create_engine(f'sqlite:///{db_path}', connect_args={'check_same_thread': False})
            models_mod.event.listen(eng, 'connect', models_mod._configure_sqlite_pragmas)
            session_cls = sessionmaker(bind=eng, autocommit=False)
            try:
                with patch.object(models_mod, 'engine', eng):
                    with session_cls() as db:
                        db.execute(text('CREATE TABLE t (id INTEGER PRIMARY KEY, val TEXT)'))
                        db.execute(text("INSERT INTO t (val) VALUES ('before_fork')"))
                        db.commit()

                    # 刻意不手动调用 eng.dispose()，保持连接留在 QueuePool 中，
                    # 验证 models.py 模块加载时注册的 os.register_at_fork 回调自动清理并保护父子进程。
                    self.assertGreater(eng.pool.checkedin(), 0)
                    old_pool = eng.pool

                    pid = os.fork()
                    if pid == 0:
                        try:
                            if eng.pool is old_pool:
                                os._exit(4)
                            errors = []

                            def _worker(idx):
                                try:
                                    with session_cls() as s:
                                        s.execute(text('INSERT INTO t (val) VALUES (:v)'), {'v': f'child_{idx}'})
                                        s.commit()
                                        rows = s.execute(text('SELECT count(*) FROM t')).scalar()
                                        assert rows >= 2
                                except Exception as exc:
                                    errors.append(exc)

                            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
                            for t in threads:
                                t.start()
                            for t in threads:
                                t.join()
                            os._exit(0 if not errors else 2)
                        except BaseException:
                            os._exit(3)

                    reaped = False
                    try:
                        # 父进程侧同样验证 fork 前 hook 已替换旧池，并并发读写后 dispose 模拟父进程退出关闭连接
                        self.assertIsNot(eng.pool, old_pool)
                        with session_cls() as parent_db:
                            parent_db.execute(text("INSERT INTO t (val) VALUES ('parent_after_fork')"))
                            parent_db.commit()
                        eng.dispose()

                        deadline = time.monotonic() + 15.0
                        status = None
                        while time.monotonic() < deadline:
                            waited_pid, waited_status = os.waitpid(pid, os.WNOHANG)
                            if waited_pid == pid:
                                status = waited_status
                                reaped = True
                                break
                            time.sleep(0.05)

                        self.assertIsNotNone(status, 'fork 子进程在 15s 内未退出')
                        self.assertTrue(os.WIFEXITED(status))
                        self.assertEqual(os.WEXITSTATUS(status), 0)

                        with session_cls() as verify_db:
                            vals = {row[0] for row in verify_db.execute(text('SELECT val FROM t')).all()}
                        self.assertIn('before_fork', vals)
                        self.assertIn('parent_after_fork', vals)
                        for idx in range(4):
                            self.assertIn(f'child_{idx}', vals)
                    finally:
                        if not reaped:
                            try:
                                os.kill(pid, signal.SIGKILL)
                            except OSError:
                                pass
                            try:
                                os.waitpid(pid, 0)
                            except OSError:
                                pass
            finally:
                eng.dispose()


if __name__ == '__main__':
    unittest.main()
