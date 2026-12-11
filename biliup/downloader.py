import logging
import re

from .engine.decorators import Plugin
from .engine.download import (
    get_url_generation,
    invalidate_download_url,
    register_active_download,
    reset_download_shutdown,
    unregister_active_download,
    stop_active_download,
    stop_all_active_downloads,
)
from .plugins import general

logger = logging.getLogger('biliup')


def download(fname, url, **kwargs):
    pg = None
    expected_gen = kwargs.pop('_expected_download_gen', None)
    override = kwargs.get('override', {})
    for plugin in Plugin.download_plugins:
        if re.match(plugin.VALID_URL_BASE, url):
            pg = plugin(fname, url)
            break
    if not pg:
        pg = general.__plugin__(fname, url)
        logger.warning(f'Not found plugin for {fname} -> {url} This may cause problems')
    explicit_overrides = set()
    for k in pg.__dict__:
        if kwargs.get(k) is not None:
            pg.__dict__[k] = kwargs.get(k)
            if kwargs.get(k) != '':
                explicit_overrides.add(k)
    if override:
        if pg.__class__ in Plugin.download_plugins:
            # 单独适配的plugin允许全覆写
            pg.__dict__.update(override)
            for k, v in override.items():
                if v not in (None, ''):
                    explicit_overrides.add(k)
            if override.get('user'):
                pg.__dict__.pop('user', None)
                pg.__dict__.update(override.get('user'))
                for k, v in override.get('user').items():
                    if v not in (None, ''):
                        explicit_overrides.add(k)
        else:
            # print("Override General plugin")
            # 通用插件只允许覆写插件存在的值
            for k in pg.__dict__:
                if k in override:
                    pg.__dict__[k] = override[k]
                    if override[k] not in (None, ''):
                        explicit_overrides.add(k)
        # print(override)
        del override
    pg._explicit_overrides = explicit_overrides
    if not register_active_download(url, pg, expected_gen=expected_gen):
        logger.info(f'跳过启动已停机或已失效的下载会话: {fname} - {url}')
        return None
    try:
        return pg.start()
    finally:
        unregister_active_download(url, pg)


def biliup_download(name, url, kwargs: dict, expected_gen=None):
    kwargs.pop('url', None)
    suffix = kwargs.get('format')
    if suffix:
        kwargs['suffix'] = suffix
    if expected_gen is not None:
        kwargs['_expected_download_gen'] = expected_gen
    return download(name, url, **kwargs)