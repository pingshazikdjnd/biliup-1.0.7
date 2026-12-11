import logging
import platform
import sys
import threading
from importlib.metadata import version

__version__ = version("biliup")

_truststore_lock = threading.Lock()
_truststore_injected = False


def inject_system_truststore() -> bool:
    """幂等注入系统根证书到标准库 ssl，失败仅记 warning 不阻断启动。"""
    global _truststore_injected
    if _truststore_injected:
        return True
    with _truststore_lock:
        if _truststore_injected:
            return True
        try:
            import truststore  # type: ignore

            truststore.inject_into_ssl()
        except Exception as exc:
            logging.getLogger('biliup').warning(
                f'注入系统根证书失败，将回退到默认 SSL 证书配置: {exc}'
            )
            return False
        _truststore_injected = True
        return True


LOG_CONF = {
    'version': 1,
    'formatters': {
        'verbose': {
            'format': "%(asctime)s %(filename)s[line:%(lineno)d](Pid:%(process)d "
                      "Tname:%(threadName)s) %(levelname)s %(message)s",
            # 'datefmt': "%Y-%m-%d %H:%M:%S"
        },
        'simple': {
            'format': '%(asctime)s %(filename)s%(lineno)d[%(levelname)s]Tname:%(threadName)s %(message)s'
        },
    },
    'handlers': {
        'console': {
            'level': logging.DEBUG,
            'class': 'logging.StreamHandler',
            'stream': sys.stdout,
            'formatter': 'simple'
        },
        'file': {
            'level': logging.DEBUG,
            'class': 'biliup.common.log.SafeRotatingFileHandler',
            'when': 'W0',
            'interval': 1,
            'backupCount': 1,
            'filename': 'ds_update.log',
            'formatter': 'verbose',
            'encoding': 'utf-8'
        }
    },
    'root': {
        'handlers': ['console'],
        'level': logging.INFO,
    },
    'loggers': {
        'biliup': {
            'handlers': ['file'],
            'level': logging.INFO,
        },
    }
}

if (3, 10, 6) > sys.version_info >= (3, 8) and platform.system() == 'Windows':
    # fix 'Event loop is closed' RuntimeError in Windows
    from asyncio import proactor_events
    from biliup.common.tools import silence_event_loop_closed

    proactor_events._ProactorBasePipeTransport.__del__ = silence_event_loop_closed(
        proactor_events._ProactorBasePipeTransport.__del__)

IS_FROZEN = False
if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
    import multiprocessing
    multiprocessing.freeze_support()
    IS_FROZEN = True
    print('running in a PyInstaller bundle')
