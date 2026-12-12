import json
import pathlib
import re
import shutil
import os
from collections import UserDict
from sqlalchemy import select


_DUMP_ALLOWED_EXTENSIONS = frozenset({'.toml', '.yaml', '.yml'})
_MAX_DUMP_PATH_LENGTH = 512
_MAX_DUMP_PATH_DEPTH = 32
_MAX_DUMP_COMPONENT_BYTES = 255
_MAX_DUMP_BASENAME_BYTES = 220


class DumpPathError(ValueError):
    """配置文件导出路径校验异常。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _has_symlink_component(path_str: str, base_dir=None) -> bool:
    """仅检查提交路径本身及其显式父路径段中是否存在符号链接，不向上穿越当前工作目录。"""
    p = pathlib.Path(path_str)
    parts = p.parts
    if not parts:
        return False
    if base_dir is not None and not p.anchor:
        cur = pathlib.Path(base_dir)
        for part in parts:
            cur = cur / part
            if os.path.islink(cur):
                return True
        return False
    cur = pathlib.Path(parts[0])
    if not p.anchor and os.path.islink(cur):
        return True
    for part in parts[1:]:
        cur = cur / part
        if os.path.islink(cur):
            return True
    return False


def resolve_safe_workspace_path(
    file_path,
    *,
    base_dir=None,
    allowed_extensions=None,
    max_path_length: int = _MAX_DUMP_PATH_LENGTH,
    max_path_depth: int = _MAX_DUMP_PATH_DEPTH,
    max_component_bytes: int = _MAX_DUMP_COMPONENT_BYTES,
    max_basename_bytes=None,
    check_parent_in_base: bool = False,
    label: str = "文件",
    allowed_ext_hint=None,
):
    """校验并将相对路径限制在当前工作目录内，返回 (原始相对路径, realpath 绝对路径)。"""
    if not isinstance(file_path, str):
        raise DumpPathError(f"{label}路径必须为非空字符串", status_code=400)
    if not file_path.strip() or file_path != file_path.strip():
        raise DumpPathError(f"{label}路径不能为空或包含首尾空白", status_code=400)
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in '\u2028\u2029' for ch in file_path):
        raise DumpPathError(f"{label}路径包含非法控制字符", status_code=400)
    try:
        encoded_path = file_path.encode('utf-8')
    except UnicodeEncodeError:
        raise DumpPathError(f"{label}路径包含非法 Unicode 字符", status_code=400)
    if len(file_path) > max_path_length or len(encoded_path) > max_path_length:
        raise DumpPathError(f"{label}路径长度超出限制", status_code=400)
    if file_path.endswith(('/', '\\')):
        raise DumpPathError(f"{label}路径不能以路径分隔符结尾", status_code=400)
    if re.match(r'^[a-zA-Z]:', file_path):
        raise DumpPathError("禁止使用带盘符的路径", status_code=403)
    norm = file_path.replace('\\', '/')
    if os.path.isabs(file_path) or norm.startswith('/'):
        raise DumpPathError("禁止使用绝对路径或 UNC 路径", status_code=403)
    parts = [part for part in norm.split('/') if part]
    if len(parts) > max_path_depth:
        raise DumpPathError(f"{label}路径目录层级过深", status_code=400)
    if not parts or '..' in parts:
        raise DumpPathError("禁止路径穿越（..）", status_code=403)
    for part in parts:
        if len(part.encode('utf-8')) > max_component_bytes:
            raise DumpPathError(f"{label}路径组件字节长度超出限制", status_code=400)
    basename = parts[-1]
    if basename in {'.', '..'}:
        raise DumpPathError(f"非法{label}路径", status_code=400)
    if max_basename_bytes is not None and len(basename.encode('utf-8')) > max_basename_bytes:
        raise DumpPathError(f"{label}文件名过长", status_code=400)
    if allowed_extensions is not None:
        _, ext = os.path.splitext(basename)
        if ext.lower() not in allowed_extensions or len(basename) <= len(ext):
            raise DumpPathError(allowed_ext_hint or f"{label}扩展名不受支持", status_code=400)
    if _has_symlink_component(file_path, base_dir=base_dir):
        raise DumpPathError(f"{label}路径及父目录禁止包含符号链接", status_code=403)

    cwd_real = os.path.realpath(base_dir or os.getcwd())
    target_real = os.path.realpath(os.path.join(cwd_real, file_path))
    parent_real = os.path.dirname(target_real)
    try:
        target_in_base = os.path.commonpath([cwd_real, target_real]) == cwd_real
        parent_in_base = (
            os.path.commonpath([cwd_real, parent_real]) == cwd_real
            if check_parent_in_base
            else True
        )
    except ValueError:
        target_in_base = False
        parent_in_base = False
    if not target_in_base or not parent_in_base or target_real == cwd_real:
        raise DumpPathError(f"{label}路径越界，仅允许访问工作目录内", status_code=403)
    return file_path, target_real


def resolve_safe_dump_path(file_path, base_dir=None):
    """校验并将导出路径限制在当前工作目录内，返回 (原始相对路径, realpath 绝对路径)。"""
    return resolve_safe_workspace_path(
        file_path,
        base_dir=base_dir,
        allowed_extensions=_DUMP_ALLOWED_EXTENSIONS,
        max_path_length=_MAX_DUMP_PATH_LENGTH,
        max_path_depth=_MAX_DUMP_PATH_DEPTH,
        max_component_bytes=_MAX_DUMP_COMPONENT_BYTES,
        max_basename_bytes=_MAX_DUMP_BASENAME_BYTES,
        check_parent_in_base=True,
        label="导出文件",
        allowed_ext_hint="导出文件扩展名仅支持 .toml / .yaml / .yml",
    )


try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


class Config(UserDict):
    def load_cookies(self, file='cookies.json'):
        if not os.path.exists(file):
            raise FileNotFoundError(file)

        if self.data.get('user') is None:
            self.data['user'] = {'cookies': {}}
        if self.data["user"].get("cookies") is None:
            self.data['user']['cookies'] = {}
        with open(file, encoding='utf-8') as stream:
            s = json.load(stream)
            for i in s["cookie_info"]["cookies"]:
                name = i["name"]
                self.data["user"]["cookies"][name] = i["value"]
            self.data["user"]["access_token"] = s["token_info"]["access_token"]

    def load_from_db(self, db):
        from biliup.database.models import Configuration, LiveStreamers
        new_data = dict(self.data)
        context = {
            'file_upload_count': self.data.get('file_upload_count', {}),
            'url_upload_count': self.data.get('url_upload_count', {}),
            'upload_filename': self.data.get('upload_filename', []),
            'PluginInfo': self.data.get('PluginInfo'),
            'sync_downloader_map': self.data.get('sync_downloader_map', {}),
        }

        for con in db.execute(select(Configuration.value).where(Configuration.key == 'config')):
            loaded = json.loads(con.value)
            if isinstance(loaded, dict):
                new_data = loaded
        new_data.update(context)
        streamers = {}
        for ls in db.scalars(select(LiveStreamers)):
            streamer_cfg = {
                k: v for k, v in ls.as_dict().items()
                if v is not None and k not in ['upload_streamers_id', 'id', 'remark']
            }
            if ls.upload_streamers_id and ls.uploadstreamers is not None:
                streamer_cfg.update({
                    k: v for k, v in ls.uploadstreamers.as_dict().items()
                    if v is not None and k not in ['id', 'template_name']
                })
                if not streamer_cfg.get('uploader'):
                    streamer_cfg['uploader'] = 'biliup-rs'
            streamers[ls.remark] = streamer_cfg
        new_data['streamers'] = streamers
        self.data = new_data

    def save_to_db(self, db):
        from biliup.database.models import Configuration, LiveStreamers, UploadStreamers
        for k, v in self['streamers'].items():
            us = UploadStreamers(**UploadStreamers.filter_parameters(
                {"template_name": k, "tags": v.pop('tags', [k]), ** v}))
            db.add(us)
            db.flush()
            url = v.pop('url')
            urls = url if isinstance(url, list) else [url]  # 兼容 url 输入字符串和列表
            for url in urls:
                ls = LiveStreamers(**LiveStreamers.filter_parameters(
                    {"upload_streamers_id": us.id, "remark": k, "url": url, ** v}))
                db.add(ls)
        del self['streamers']
        configuration = Configuration(key='config', value=json.dumps(self.data))
        db.add(configuration)
        db.commit()

    def load(self, file):
        import yaml
        if file is None:
            if pathlib.Path('config.yaml').exists():
                file = open('config.yaml', 'rb')
            elif pathlib.Path('config.toml').exists():
                self.data['toml'] = True
                file = open('config.toml', "rb")
            else:
                raise FileNotFoundError('未找到配置文件，请先创建配置文件')
        with file as stream:
            if file.name.endswith('.toml'):
                self.data = tomllib.load(stream)
            else:
                self.data = yaml.load(stream, Loader=yaml.FullLoader)

    def create_without_config_input(self, file):
        import yaml
        if file is None:
            if pathlib.Path('config.toml').exists():
                file = open('config.toml', 'rb')
            elif pathlib.Path('config.yaml').exists():
                file = open('config.yaml', encoding='utf-8')
            else:
                try:
                    from importlib.resources import files
                except ImportError:
                    from importlib_resources import files
                shutil.copy(files("biliup.web").joinpath('public/config.toml'), '.')
                file = open('config.toml', 'rb')

            # else:
            #     try:
            #         from importlib.resources import files
            #     except ImportError:
            #         # Try backported to PY<37 `importlib_resources`.
            #         from importlib_resources import files
            #     shutil.copy(files("biliup.web").joinpath('public/config.yaml'), 'common')
            #     file = open('config.yaml', encoding='utf-8')

        with file as stream:
            if file.name.endswith('.toml'):
                self.data = tomllib.load(stream)
                self.data['toml'] = True
            else:
                self.data = yaml.load(stream, Loader=yaml.FullLoader)

    def save(self):
        if self.data.get('toml'):
            import tempfile
            import tomli_w
            target_path = os.path.realpath('config.toml') if os.path.islink('config.toml') else 'config.toml'
            target_dir = os.path.dirname(target_path) or '.'
            old_data = {}
            if os.path.exists(target_path):
                with open(target_path, 'rb') as stream:
                    loaded = tomllib.load(stream)
                    if isinstance(loaded, dict):
                        old_data = loaded
            for key in ("lines", "threads", "streamers"):
                if key in self.data and self.data[key] is not None:
                    old_data[key] = self.data[key]
            tmp_path = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode='wb',
                    dir=target_dir,
                    prefix='.config.toml.',
                    suffix='.tmp',
                    delete=False,
                ) as tmp:
                    tmp_path = tmp.name
                    tomli_w.dump(old_data, tmp)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                if os.path.exists(target_path):
                    try:
                        shutil.copymode(target_path, tmp_path)
                    except OSError:
                        pass
                os.replace(tmp_path, target_path)
            except Exception:
                if tmp_path and os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
                raise
        else:
            import tempfile
            import yaml
            target_path = os.path.realpath('config.yaml') if os.path.islink('config.yaml') else 'config.yaml'
            target_dir = os.path.dirname(target_path) or '.'
            old_data = {}
            if os.path.exists(target_path):
                with open(target_path, 'r', encoding='utf-8') as stream:
                    loaded = yaml.safe_load(stream)
                    if isinstance(loaded, dict):
                        old_data = loaded

            user_data = self.data.get("user")
            if isinstance(user_data, dict):
                if not isinstance(old_data.get("user"), dict):
                    old_data["user"] = {}
                if "cookies" in user_data:
                    old_data["user"]["cookies"] = user_data["cookies"]
                if "access_token" in user_data:
                    old_data["user"]["access_token"] = user_data["access_token"]

            for key in ("lines", "threads", "streamers"):
                if key in self.data:
                    old_data[key] = self.data[key]

            tmp_path = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode='w',
                    encoding='utf-8',
                    dir=target_dir,
                    prefix='.config.yaml.',
                    suffix='.tmp',
                    delete=False,
                ) as tmp:
                    tmp_path = tmp.name
                    yaml.safe_dump(old_data, tmp, default_flow_style=False, allow_unicode=True)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                if os.path.exists(target_path):
                    try:
                        shutil.copymode(target_path, tmp_path)
                    except OSError:
                        pass
                os.replace(tmp_path, target_path)
            except Exception:
                if tmp_path and os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
                raise

    def dump(self, file):
        """ 转储到旧版配置文件 """
        if file is None or file == '':
            file = 'config.toml'
        file, target_real = resolve_safe_dump_path(file)
        if os.path.exists(target_real):
            from datetime import datetime
            import logging
            logger = logging.getLogger('biliup')
            ts = datetime.now().strftime("%Y%m%d%H%M%S")
            suffix_idx = 0
            while True:
                collision = '' if suffix_idx == 0 else f'.{suffix_idx}'
                new_name = f'{file}.backup.{ts}{collision}'
                backup_real = f'{target_real}.backup.{ts}{collision}'
                if not os.path.exists(backup_real):
                    break
                suffix_idx += 1
            logger.info(f"{file} 文件已存在，已将原文件重命名为 {new_name}")
            os.rename(target_real, backup_real)
        exclude_keys = ['PluginInfo', 'upload_filename', 'url_upload_count', 'file_upload_count', 'sync_downloader_map']
        temp = {k: v for k, v in self.data.items() if k not in exclude_keys}
        if target_real.lower().endswith(('.yaml', '.yml')):
            import yaml
            with open(target_real, 'w+', encoding='utf-8') as stream:
                yaml.dump(temp, stream, default_flow_style=False, allow_unicode=True)
        else:
            import tomli_w
            def _strip_none_for_toml(obj):
                if isinstance(obj, dict):
                    return {k: _strip_none_for_toml(v) for k, v in obj.items() if v is not None}
                if isinstance(obj, list):
                    return [_strip_none_for_toml(item) for item in obj if item is not None]
                return obj
            # print(config)
            with open(target_real, 'wb') as stream:
                tomli_w.dump(_strip_none_for_toml(temp), stream)
        return file


config = Config()
