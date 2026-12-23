import asyncio
import base64
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.parse
from dataclasses import asdict, dataclass, field, InitVar
from json import JSONDecodeError
from os.path import splitext, basename
from typing import Union, Any, List, Optional, Callable
from urllib import parse
from urllib.parse import quote

import aiohttp
import requests.utils
import rsa
import xml.etree.ElementTree as ET
from requests.adapters import HTTPAdapter, Retry

from biliup.config import config
from ..engine import Plugin
from ..engine.upload import UploadBase, logger


_UPOS_PRESET_LINES = {
    'bda': ("upcdn=bda&probe_version=20221109", "//upos-cs-upcdnbda.bilivideo.com/OK", 'bda'),
    'bda2': ("upcdn=bda2&probe_version=20221109", "//upos-cs-upcdnbda2.bilivideo.com/OK", 'bda2'),
    'cs-bda2': ("upcdn=bda2&probe_version=20221109", "//upos-cs-upcdnbda2.bilivideo.com/OK", 'bda2'),
    'ws': ("upcdn=ws&probe_version=20221109", "//upos-cs-upcdnws.bilivideo.com/OK", 'ws'),
    'qn': ("upcdn=qn&probe_version=20221109", "//upos-cs-upcdnqn.bilivideo.com/OK", 'qn'),
    'cs-qn': ("upcdn=qn&probe_version=20221109", "//upos-cs-upcdnqn.bilivideo.com/OK", 'qn'),
    'bldsa': ("upcdn=bldsa&probe_version=20221109", "//upos-cs-upcdnbldsa.bilivideo.com/OK", 'bldsa'),
    'cnbldsa': ("zone=cs&upcdn=cnbldsa&probe_version=20221109", "//upos-cs-upcdnbldsa.bilivideo.cn/OK", 'cnbldsa'),
    'andsa': ("zone=cs&upcdn=andsa&probe_version=20221109", "//c3350892csdsa.anitama.cn/OK", 'andsa'),
    'atdsa': ("zone=cs&upcdn=atdsa&probe_version=20221109", "//c3350892csdsa.anitama.net/OK", 'atdsa'),
    'cnbd': ("probe_version=20221109&upcdn=cnbd&zone=cs", "//upos-cs-upcdnbd.bilivideo.cn/OK", 'cnbd'),
    'anbd': ("probe_version=20221109&upcdn=anbd&zone=cs", "//c3350892csbd.anitama.cn/OK", 'anbd'),
    'atbd': ("probe_version=20221109&upcdn=atbd&zone=cs", "//c3350892csbd.anitama.net/OK", 'atbd'),
    'tx': ("upcdn=tx&probe_version=20221109", "//upos-cs-upcdntx.bilivideo.com/OK", 'tx'),
    'cntx': ("zone=cs&upcdn=cntx&probe_version=20221109", "//upos-cs-upcdntx.bilivideo.cn/OK", 'cntx'),
    'antx': ("zone=cs&upcdn=antx&probe_version=20221109", "//c3350892cstx.anitama.cn/OK", 'antx'),
    'attx': ("zone=cs&upcdn=attx&probe_version=20221109", "//c3350892cstx.anitama.net/OK", 'attx'),
    'txa': ("upcdn=txa&probe_version=20221109", "//upos-cs-upcdntxa.bilivideo.com/OK", 'txa'),
    'alia': ("zone=cs&upcdn=alia&probe_version=20221109", "//upos-cs-upcdnalia.bilivideo.com/OK", 'alia'),
    'estx': ("probe_version=20250923&upcdn=estx&zone=cs", "//e17962d5cstx.esheep.com/OK", 'estx'),
    'akbd': ("probe_version=20250923&upcdn=akbd&zone=cs", "//bb27c891csbd.aikobo.cn/OK", 'akbd'),
}


@Plugin.upload(platform="bili_web")
class BiliWeb(UploadBase):
    def __init__(
        self,
        principal,
        data,
        user=None,
        user_cookie='cookies.json',
        submit_api: Optional[str] = 'web',
        copyright: int = 2,
        postprocessor: Optional[Callable] = None,
        dtime: Optional[int] = None,
        dynamic='',
        lines: Optional[str] = 'AUTO',
        threads: int = 3,
        tid: int = 122,
        tags: Optional[List[str]] = None,
        cover_path=None,
        description='',
        credits=None,
        dolby=0,
        hires=0,
        no_reprint=0,
        is_only_self=0,
        charging_pay=0,
        copyright_source=None,
        extra_fields="",
        section_id: Optional[int] = None,
        up_close_reply=0,
        up_selection_reply=0,
        up_close_danmu=0,
        tid_v2: Optional[int] = None,
    ):
        """
        :param principal:
        :param data:
        :param user_cookie: 投稿用户cookie文件
        :param submit_api:
        :param copyright:
        :param postprocessor:
        :param dtime: 延时发布时间。需距离提交大于4小时，格式为10位时间戳
        :param dynamic:
        :param lines: 上传线路
        :param threads: 上传线程数
        :param tid: 稿件分区
        :param tags: 稿件标签
        :param cover_path: 稿件封面路径
        :param description: 视频简介
        :param credits: ???
        :param section_id: 合集的节ID，设置后上传完成自动添加到对应合集
        """
        super().__init__(principal, data, persistence_path='bili.cookie', postprocessor=postprocessor)
        if tags is None:
            tags = []
        else:
            tags = [str(tag).format(streamer=self.data['name']) for tag in tags]
        self.user = user or {}  # 旧版本的登录用户
        self.user_cookie = user_cookie # 新版本的登录用户cookie文件
        self.lines = lines
        self.submit_api = submit_api or 'web'
        self.threads = threads
        self.tid = tid
        self.tid_v2 = tid_v2
        self.tags = tags
        if cover_path:
            self.cover_path = cover_path
        elif "live_cover_path" in self.data:
            self.cover_path = self.data["live_cover_path"]
        else:
            self.cover_path = None
        self.desc = description
        self.credits = credits if credits else []
        self.dynamic = dynamic
        self.copyright = copyright
        self.copyright_source = copyright_source
        self.dtime = dtime
        self.dolby = dolby
        self.hires = hires
        self.no_reprint = no_reprint
        self.is_only_self = is_only_self
        self.charging_pay = charging_pay
        if 'extra_fields' in data:
            self.extra_fields = data.get('extra_fields', '')
        else:
            self.extra_fields = extra_fields
        self.section_id = section_id
        self.up_close_reply = bool(up_close_reply)
        self.up_selection_reply = bool(up_selection_reply)
        self.up_close_danmu = bool(up_close_danmu)

    def upload(
        self,
        file_list: List[UploadBase.FileInfo],
        database_row_id: int = 0
    ) -> List[UploadBase.FileInfo]:
        '''
        上传视频
        :param file_list: 视频文件名列表
        :param database_row_id: 数据库行ID
        :return: 上传结果
        '''
        logger.info(f"开始上传视频 {database_row_id}")
        video = Data()
        video.dynamic = self.dynamic
        video.dolby = self.dolby
        video.lossless_music = self.hires
        video.no_reprint = self.no_reprint
        video.is_only_self = self.is_only_self
        video.charging_pay = self.charging_pay
        video.up_close_reply = self.up_close_reply
        video.up_selection_reply = self.up_selection_reply
        video.up_close_danmu = self.up_close_danmu
        video.extra_fields = self.extra_fields
        with BiliBili(video) as bili:
            bili.app_key = self.user.get('app_key')
            bili.appsec = self.user.get('appsec')
            bili.login(self.persistence_path, self.user_cookie)
            for file in file_list:
                video_part = bili.upload_file(file.video, self.lines, self.threads)  # 上传视频
                video_part['title'] = video_part['title'][:80]
                video.append(video_part)  # 添加已经上传的视频
            video.title = self.data["format_title"][:80]  # 稿件标题限制80字
            if self.credits:
                video.desc_v2 = self.creditsToDesc_v2()
            else:
                video.desc_v2=[{
                    "raw_text": self.desc,
                    "biz_id": "",
                    "type": 1
                }]
            video.desc = self.desc
            video.copyright = self.copyright
            if self.copyright == 2:
                video.source = self.copyright_source if self.copyright_source else (self.data.get("url") or "")  # 添加转载地址说明
            # 设置视频分区,默认为174 生活，其他分区
            video.tid = self.tid
            video.tid_v2 = self.tid_v2
            video.set_tag(self.tags)
            if self.dtime:
                video.delay_time(int(time.time()) + self.dtime)
            if self.cover_path:
                video.cover = bili.cover_up(self.cover_path).replace('http:', '')
            ret = bili.submit(self.submit_api)  # 提交视频
            logger.info(f"上传成功: {ret}")

            # 如果配置了 section_id，自动将视频添加到合集
            if self.section_id:
                try:
                    aid = ret.get('data', {}).get('aid')
                    if aid:
                        ep_info = bili.get_archive_episode_info(aid, fallback_title=video.title)
                        result = bili.add_to_season(self.section_id, [{
                            'aid': ep_info['aid'],
                            'cid': ep_info['cid'],
                            'title': ep_info['title'],
                            'charging_pay': 0,
                        }])
                        logger.info(f"已添加到合集(section_id={self.section_id}): {result}")
                    else:
                        logger.warning(f"提交成功但未获取到aid，无法添加到合集: {ret}")
                except Exception as e:
                    logger.error(f"添加到合集失败(section_id={self.section_id}): {e}")

        return file_list

    def creditsToDesc_v2(self):
            desc_v2 = []
            desc_v2_tmp = self.desc
            for credit in self.credits:
                try :
                    num = desc_v2_tmp.index("@credit")
                    desc_v2.append({
                        "raw_text": " "+desc_v2_tmp[:num],
                        "biz_id": "",
                        "type": 1
                    })
                    desc_v2.append({
                        "raw_text": credit["username"],
                        "biz_id": str(credit["uid"]),
                        "type": 2
                    })
                    self.desc = self.desc.replace(
                        "@credit", "@"+credit["username"]+"  ", 1)
                    desc_v2_tmp = desc_v2_tmp[num+7:]
                except ValueError:
                    logger.error('简介中的@credit占位符少于credits的数量,替换失败')
                    break
            desc_v2.append({
                "raw_text": " "+desc_v2_tmp,
                "biz_id": "",
                "type": 1
            })
            desc_v2[0]["raw_text"] = desc_v2[0]["raw_text"][1:]  # 开头空格会导致识别简介过长
            return desc_v2

class BiliBili:
    def __init__(self, video: 'Data'):
        self.app_key = None
        self.appsec = None
        if self.app_key is None or self.appsec is None:
            self.app_key = 'ae57252b0c09105d'
            self.appsec = 'c75875c596a69eb55bd119e74b07cfe3'
        self.__session = requests.Session()
        self.video = video
        self.__session.mount('https://', HTTPAdapter(max_retries=Retry(total=5)))
        self.__session.headers.update({
            'user-agent': "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/63.0.3239.108",
            'referer': "https://www.bilibili.com/",
            'connection': 'keep-alive'
        })
        self.cookies = None
        self.access_token = None
        self.refresh_token = None
        self.account = None
        self.__bili_jct = None
        self._auto_os = None
        self.persistence_path = 'engine/bili.cookie'

    def check_tag(self, tag):
        r = self.__session.get("https://member.bilibili.com/x/vupre/web/topic/tag/check?tag=" + tag).json()
        if r["code"] == 0:
            return True
        else:
            return False

    def get_qrcode(self):
        params = {
            "appkey": "4409e2ce8ffd12b8",
            "local_id": "0",
            "ts": int(time.time()),
        }
        params["sign"] = hashlib.md5(
            f"{urllib.parse.urlencode(params)}59b43e04ad6965f34319062b478f83dd".encode()).hexdigest()
        response = self.__session.post("https://passport.bilibili.com/x/passport-tv-login/qrcode/auth_code", data=params,
                                       timeout=5)
        r = response.json()
        if r and r["code"] == 0:
            return r

    async def login_by_qrcode(self, value):
        params = {
            "appkey": "4409e2ce8ffd12b8",
            "auth_code": value["data"]["auth_code"],
            "local_id": "0",
            "ts": int(time.time()),
        }
        params["sign"] = hashlib.md5(
            f"{urllib.parse.urlencode(params)}59b43e04ad6965f34319062b478f83dd".encode()).hexdigest()
        for i in range(0, 120):
            await asyncio.sleep(1)
            response = self.__session.post("https://passport.bilibili.com/x/passport-tv-login/qrcode/poll", data=params,
                                           timeout=5)
            r = response.json()
            if r and r["code"] == 0:
                return r
        raise TimeoutError("Qrcode timeout")

    def tid_archive(self, cookies):
        requests.utils.add_dict_to_cookiejar(self.__session.cookies, cookies)
        response = self.__session.get("https://member.bilibili.com/x/vupre/web/archive/pre")
        return response.json()

    def myinfo(self, cookies):
        requests.utils.add_dict_to_cookiejar(self.__session.cookies, cookies)
        response = self.__session.get('https://api.bilibili.com/x/space/myinfo')
        return response.json()

    def login(self, persistence_path, user_cookie):
        self.persistence_path = user_cookie
        if self.persistence_path and os.path.isfile(self.persistence_path):
            print('使用持久化内容上传')
            self.load()
        elif not self.account:
            raise FileNotFoundError(self.persistence_path)
        if self.cookies:
            try:
                self.login_by_cookies(self.cookies)
                return
            except Exception:
                logger.exception('login error')
                if not self.account:
                    raise
                self.login_by_password(**self.account)
        else:
            if not self.account:
                raise RuntimeError(f'Cookie invalid or empty: {self.persistence_path}')
            self.login_by_password(**self.account)
        self.store()

    def load(self):
        try:
            with open(self.persistence_path) as f:
                self.cookies = json.load(f)
                self.access_token = self.cookies['token_info']['access_token']
                self.refresh_token = self.cookies['token_info']['refresh_token']
        except (JSONDecodeError, KeyError):
            logger.exception('加载cookie出错')

    def store(self):
        target_dir = os.path.dirname(os.path.abspath(self.persistence_path))
        os.makedirs(target_dir, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix='.cookie_', suffix='.tmp', dir=target_dir)
        try:
            if os.name == 'posix':
                os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                fd = None
                json.dump(
                    {
                        **(self.cookies or {}),
                        'access_token': self.access_token,
                        'refresh_token': self.refresh_token,
                    },
                    f,
                )
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.persistence_path)
            tmp_path = None
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp_path is not None and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def send_sms(self, phone_number, country_code):
        params = {
            "actionKey": "appkey",
            "appkey": "783bbb7264451d82",
            "build": 6510400,
            "channel": "bili",
            "cid": country_code,
            "device": "phone",
            "mobi_app": "android",
            "platform": "android",
            "tel": phone_number,
            "ts": int(time.time()),
        }
        sign = hashlib.md5(f"{urllib.parse.urlencode(params)}2653583c8873dea268ab9386918b1d65".encode()).hexdigest()
        payload = f"{urllib.parse.urlencode(params)}&sign={sign}"
        response = self.__session.post("https://passport.bilibili.com/x/passport-login/sms/send", data=payload,
                                       timeout=5)
        return response.json()

    def login_by_sms(self, code, params):
        params["code"] = code
        params["sign"] = hashlib.md5(
            f"{urllib.parse.urlencode(params)}59b43e04ad6965f34319062b478f83dd".encode()).hexdigest()
        response = self.__session.post("https://passport.bilibili.com/x/passport-login/login/sms", data=params,
                                       timeout=5)
        r = response.json()
        if r and r["code"] == 0:
            return r

    def login_by_password(self, username, password):
        print('使用账号上传')
        key_hash, pub_key = self.get_key()
        encrypt_password = base64.b64encode(rsa.encrypt(f'{key_hash}{password}'.encode(), pub_key))
        payload = {
            "actionKey": 'appkey',
            "appkey": self.app_key,
            "build": 6270200,
            "captcha": '',
            "challenge": '',
            "channel": 'bili',
            "device": 'phone',
            "mobi_app": 'android',
            "password": encrypt_password,
            "permission": 'ALL',
            "platform": 'android',
            "seccode": "",
            "subid": 1,
            "ts": int(time.time()),
            "username": username,
            "validate": "",
        }
        response = self.__session.post("https://passport.bilibili.com/x/passport-login/oauth2/login", timeout=5,
                                       data={**payload, 'sign': self.sign(parse.urlencode(payload))})
        r = response.json()
        if r['code'] != 0 or r.get('data') is None or r['data'].get('cookie_info') is None:
            raise RuntimeError(r)
        try:
            for cookie in r['data']['cookie_info']['cookies']:
                self.__session.cookies.set(cookie['name'], cookie['value'])
                if 'bili_jct' == cookie['name']:
                    self.__bili_jct = cookie['value']
            self.cookies = self.__session.cookies.get_dict()
            self.access_token = r['data']['token_info']['access_token']
            self.refresh_token = r['data']['token_info']['refresh_token']
        except:
            raise RuntimeError(r)
        return r

    def login_by_cookies(self, cookie):
        logger.info(f'{self.__class__.__name__}: login by cookies')
        if not isinstance(cookie, dict):
            raise ValueError(f"Invalid cookie format: expected dict, got {type(cookie).__name__}")
        if 'cookie_info' in cookie:
            cookie_info = cookie.get('cookie_info')
            cookie_list = cookie_info.get('cookies') if isinstance(cookie_info, dict) else None
            if not isinstance(cookie_list, list):
                raise ValueError("Invalid cookie_info format: expected dict with cookies list")
            cookies_dict = {}
            for c in cookie_list:
                if not isinstance(c, dict) or 'name' not in c or 'value' not in c:
                    raise ValueError("Invalid cookie item in cookie_info.cookies")
                if c['name'] is not None and c['value'] is not None:
                    cookies_dict[str(c['name'])] = str(c['value'])
        else:
            cookies_dict = {}
            for k, v in cookie.items():
                if v is None:
                    continue
                if not isinstance(k, str) or isinstance(v, (dict, list, tuple, set)):
                    raise ValueError(f"Invalid cookie entry for key {k!r}")
                cookies_dict[k] = str(v)
        requests.utils.add_dict_to_cookiejar(self.__session.cookies, cookies_dict)
        if 'bili_jct' in cookies_dict:
            self.__bili_jct = cookies_dict['bili_jct']
        data = self.__session.get("https://api.bilibili.com/x/web-interface/nav", timeout=5).json()
        if data["code"] != 0:
            raise Exception(data)
        print('使用cookies上传')

    def sign(self, param):
        return hashlib.md5(f"{param}{self.appsec}".encode()).hexdigest()

    def get_key(self):
        url = "https://passport.bilibili.com/x/passport-login/web/key"
        payload = {
            'appkey': f'{self.app_key}',
            'sign': self.sign(f"appkey={self.app_key}"),
        }
        response = self.__session.get(url, data=payload, timeout=5)
        r = response.json()
        if r and r["code"] == 0:
            return r['data']['hash'], rsa.PublicKey.load_pkcs1_openssl_pem(r['data']['key'].encode())

    def probe(self):
        ret = self.__session.get('https://member.bilibili.com/preupload?r=probe', timeout=5).json()
        logger.info(f"线路:{ret['lines']}")
        data, auto_os = None, None
        min_cost = 0
        if ret['probe'].get('get'):
            method = 'get'
        else:
            method = 'post'
            data = bytes(int(1024 * 0.1 * 1024))
        for line in ret['lines']:
            start = time.perf_counter()
            try:
                test = self.__session.request(method, f"https:{line['probe_url']}", data=data, timeout=30)
            except requests.RequestException as e:
                logger.warning(f"线路探测失败 {line.get('query')}: {e}")
                continue
            cost = time.perf_counter() - start
            print(line['query'], cost)
            if test.status_code != 200:
                continue
            if not min_cost or min_cost > cost:
                auto_os = line
                min_cost = cost
        if auto_os is None:
            raise RuntimeError("All upload probe lines failed")
        auto_os['cost'] = min_cost
        return auto_os

    def upload_file(self, filepath: str, lines='AUTO', tasks=3):
        """上传本地视频文件,返回视频信息dict
        b站目前支持4种上传线路upos, kodo, gcs, bos
        gcs: {"os":"gcs","query":"bucket=bvcupcdngcsus&probe_version=20221109",
        "probe_url":"//storage.googleapis.com/bvcupcdngcsus/OK"},
        bos: {"os":"bos","query":"bucket=bvcupcdnboshb&probe_version=20221109",
        "probe_url":"??"}
        """
        if not self._auto_os:
            preset = _UPOS_PRESET_LINES.get(lines)
            if preset is not None:
                query_str, probe_url_str, preferred_upos_cdn = preset
                self._auto_os = {
                    "os": "upos",
                    "query": query_str,
                    "probe_url": probe_url_str,
                    "preferred_upos_cdn": preferred_upos_cdn,
                }
            else:
                self._auto_os = self.probe()
            logger.info(f"线路选择 => {self._auto_os['os']}: {self._auto_os['query']}. time: {self._auto_os.get('cost')}")
        preferred_upos_cdn = self._auto_os.get("preferred_upos_cdn")
        if self._auto_os['os'] == 'upos':
            upload = self.upos
        # elif self._auto_os['os'] == 'cos':
        #     upload = self.cos
        # elif self._auto_os['os'] == 'cos-internal':
        #     upload = lambda *args, **kwargs: self.cos(*args, **kwargs, internal=True)
        # elif self._auto_os['os'] == 'kodo':
        #     upload = self.kodo
        else:
            logger.error(f"NoSearch:{self._auto_os['os']}")
            raise NotImplementedError(self._auto_os['os'])
        logger.info(f"os: {self._auto_os['os']}")
        total_size = os.path.getsize(filepath)
        with open(filepath, 'rb') as f:
            query = {
                'r': self._auto_os['os'] if self._auto_os['os'] != 'cos-internal' else 'cos',
                'profile': 'ugcupos/bup' if 'upos' == self._auto_os['os'] else "ugcupos/bupfetch",
                'ssl': 0,
                'version': '2.8.12',
                'build': 2081200,
                'name': f.name,
                'size': total_size,
            }
            resp = self.__session.get(
                f"https://member.bilibili.com/preupload?{self._auto_os['query']}", params=query,
                timeout=5)
            ret = resp.json()
            logger.debug(f"preupload: {ret}")
            if preferred_upos_cdn:
                original_endpoint: str = ret['endpoint']
                probe_url: str = self._auto_os.get('probe_url') or ''
                if probe_url and (not original_endpoint or original_endpoint not in probe_url):
                    matched_endpoint = next(
                        (ep for ep in (ret.get('endpoints') or []) if ep and ep in probe_url),
                        None,
                    )
                    if matched_endpoint:
                        logger.debug(
                            f"Preferred UpOS CDN {preferred_upos_cdn}: {original_endpoint} => {matched_endpoint}"
                        )
                        ret['endpoint'] = matched_endpoint
                    elif (
                        re.match(r'//upos-(sz|cs)-upcdn(bda2|ws|qn)\.bilivideo\.com', original_endpoint)
                        and re.fullmatch(r'bda2|qn|ws', preferred_upos_cdn)
                    ):
                        logger.debug(f"Preferred UpOS CDN: {preferred_upos_cdn}")
                        new_endpoint = re.sub(r'upcdn(bda2|qn|ws)', f'upcdn{preferred_upos_cdn}', original_endpoint)
                        logger.debug(f"{original_endpoint} => {new_endpoint}")
                        ret['endpoint'] = new_endpoint
                    else:
                        logger.warning(
                            f"Preferred UpOS CDN {preferred_upos_cdn} endpoint not found in preupload endpoints "
                            f"(assigned={original_endpoint}), keeping assigned endpoint"
                        )
            return asyncio.run(upload(f, total_size, ret, tasks=tasks))

    async def cos(self, file, total_size, ret, chunk_size=10485760, tasks=3, internal=False):
        filename = file.name
        url = ret["url"]
        if internal:
            url = url.replace("cos.accelerate", "cos-internal.ap-shanghai")
        biz_id = ret["biz_id"]
        post_headers = {
            "Authorization": ret["post_auth"],
        }
        put_headers = {
            "Authorization": ret["put_auth"],
        }

        initiate_multipart_upload_result = ET.fromstring(self.__session.post(f'{url}?uploads&output=json', timeout=5,
                                                                             headers=post_headers).content)
        upload_id = initiate_multipart_upload_result.find('UploadId').text
        # 开始上传
        parts = []  # 分块信息
        chunks = math.ceil(total_size / chunk_size)  # 获取分块数量

        async def upload_chunk(session, chunks_data, params):
            async with session.put(url, params=params, raise_for_status=True,
                                   data=chunks_data, headers=put_headers) as r:
                end = time.perf_counter() - start
                parts.append({"Part": {"PartNumber": params['chunk'] + 1, "ETag": r.headers['Etag']}})
                sys.stdout.write(f"\r{params['end'] / 1000 / 1000 / end:.2f}MB/s "
                                 f"=> {params['partNumber'] / chunks:.1%}")

        start = time.perf_counter()
        await self._upload({
            'uploadId': upload_id,
            'chunks': chunks,
            'total': total_size
        }, file, chunk_size, upload_chunk, tasks=tasks)
        cost = time.perf_counter() - start
        fetch_headers = {
            "X-Upos-Fetch-Source": ret["fetch_headers"]["X-Upos-Fetch-Source"],
            "X-Upos-Auth": ret["fetch_headers"]["X-Upos-Auth"],
            "Fetch-Header-Authorization": ret["fetch_headers"]["Fetch-Header-Authorization"]
        }
        parts = sorted(parts, key=lambda x: x['Part']['PartNumber'])
        complete_multipart_upload = ET.Element('CompleteMultipartUpload')
        for part in parts:
            part_et = ET.SubElement(complete_multipart_upload, 'Part')
            part_number = ET.SubElement(part_et, 'PartNumber')
            part_number.text = str(part['Part']['PartNumber'])
            e_tag = ET.SubElement(part_et, 'ETag')
            e_tag.text = part['Part']['ETag']
        xml = ET.tostring(complete_multipart_upload)
        ii = 0
        while ii <= 3:
            try:
                res = self.__session.post(url, params={'uploadId': upload_id}, data=xml, headers=post_headers,
                                          timeout=15)
                if res.status_code == 200:
                    break
                raise IOError(res.text)
            except IOError:
                ii += 1
                logger.info("请求合并分片出现问题，尝试重连，次数：" + str(ii))
                time.sleep(15)
        ii = 0
        while ii <= 3:
            try:
                res = self.__session.post("https:" + ret["fetch_url"], headers=fetch_headers, timeout=15).json()
                if res.get('OK') == 1:
                    logger.info(f'{filename} uploaded >> {total_size / 1000 / 1000 / cost:.2f}MB/s. {res}')
                    return {"title": splitext(filename)[0], "filename": ret["bili_filename"], "desc": ""}
                raise IOError(res)
            except IOError:
                ii += 1
                logger.info("上传出现问题，尝试重连，次数：" + str(ii))
                time.sleep(15)

    async def kodo(self, file, total_size, ret, chunk_size=4194304, tasks=3):
        filename = file.name
        bili_filename = ret['bili_filename']
        key = ret['key']
        endpoint = f"https:{ret['endpoint']}"
        token = ret['uptoken']
        fetch_url = ret['fetch_url']
        fetch_headers = ret['fetch_headers']
        url = f'{endpoint}/mkblk'
        headers = {
            'Authorization': f"UpToken {token}",
        }
        # 开始上传
        parts = []  # 分块信息
        chunks = math.ceil(total_size / chunk_size)  # 获取分块数量

        async def upload_chunk(session, chunks_data, params):
            async with session.post(f'{url}/{len(chunks_data)}',
                                    data=chunks_data, headers=headers) as response:
                end = time.perf_counter() - start
                ctx = await response.json()
                parts.append({"index": params['chunk'], "ctx": ctx['ctx']})
                sys.stdout.write(f"\r{params['end'] / 1000 / 1000 / end:.2f}MB/s "
                                 f"=> {params['partNumber'] / chunks:.1%}")

        start = time.perf_counter()
        await self._upload({}, file, chunk_size, upload_chunk, tasks=tasks)
        cost = time.perf_counter() - start

        logger.info(f'{filename} uploaded >> {total_size / 1000 / 1000 / cost:.2f}MB/s')
        parts.sort(key=lambda x: x['index'])
        self.__session.post(f"{endpoint}/mkfile/{total_size}/key/{base64.urlsafe_b64encode(key.encode()).decode()}",
                            data=','.join(map(lambda x: x['ctx'], parts)), headers=headers, timeout=10)
        r = self.__session.post(f"https:{fetch_url}", headers=fetch_headers, timeout=5).json()
        if r["OK"] != 1:
            raise Exception(r)
        return {"title": splitext(filename)[0], "filename": bili_filename, "desc": ""}

    async def upos(self, file, total_size, ret, tasks=3):
        filename = file.name
        chunk_size = ret['chunk_size']
        auth = ret["auth"]
        endpoint = ret["endpoint"]
        biz_id = ret["biz_id"]
        upos_uri = ret["upos_uri"]
        url = f"https:{endpoint}/{upos_uri.replace('upos://', '')}"  # 视频上传路径
        headers = {
            "X-Upos-Auth": auth
        }
        # 向上传地址申请上传，得到上传id等信息
        upload_id = self.__session.post(f'{url}?uploads&output=json', timeout=15,
                                        headers=headers).json()["upload_id"]
        # 开始上传
        parts = []  # 分块信息
        chunks = math.ceil(total_size / chunk_size)  # 获取分块数量

        async def upload_chunk(session, chunks_data, params):
            async with session.put(url, params=params, raise_for_status=True,
                                   data=chunks_data, headers=headers):
                end = time.perf_counter() - start
                parts.append({"partNumber": params['chunk'] + 1, "eTag": "etag"})
                sys.stdout.write(f"\r{params['end'] / 1000 / 1000 / end:.2f}MB/s "
                                 f"=> {params['partNumber'] / chunks:.1%}")

        start = time.perf_counter()
        await self._upload({
            'uploadId': upload_id,
            'chunks': chunks,
            'total': total_size
        }, file, chunk_size, upload_chunk, tasks=tasks)
        cost = time.perf_counter() - start
        p = {
            'name': filename,
            'uploadId': upload_id,
            'biz_id': biz_id,
            'output': 'json',
            'profile': 'ugcupos/bup'
        }
        attempt = 0
        last_err = None
        parts.sort(key=lambda x: x["partNumber"])
        while attempt <= 5:  # 一旦放弃就会丢失前面所有的进度，多试几次吧
            try:
                r = self.__session.post(url, params=p, json={"parts": parts}, headers=headers, timeout=15).json()
                if r.get('OK') == 1:
                    logger.info(f'{filename} uploaded >> {total_size / 1000 / 1000 / cost:.2f}MB/s. {r}')
                    return {"title": splitext(filename)[0], "filename": splitext(basename(upos_uri))[0], "desc": ""}
                raise IOError(r)
            except (IOError, requests.RequestException, ValueError) as e:
                last_err = e
                attempt += 1
                logger.info(f"请求合并分片时出现问题，尝试重连，次数：" + str(attempt))
                if attempt <= 5:
                    time.sleep(15)
        raise RuntimeError(f"upos merge failed after retries: {last_err}")

    @staticmethod
    async def _upload(params, file, chunk_size, afunc, tasks=3):
        params['chunk'] = -1

        async def upload_chunk():
            while True:
                chunks_data = file.read(chunk_size)
                if not chunks_data:
                    return
                params['chunk'] += 1
                params['size'] = len(chunks_data)
                params['partNumber'] = params['chunk'] + 1
                params['start'] = params['chunk'] * chunk_size
                params['end'] = params['start'] + params['size']
                clone = params.copy()
                last_err = None
                for i in range(10):
                    try:
                        await afunc(session, chunks_data, clone)
                        break
                    except (asyncio.TimeoutError, aiohttp.ClientError) as e:
                        last_err = e
                        logger.error(f"retry chunk{clone['chunk']} >> {i + 1}. {e}")
                else:
                    raise RuntimeError(f"Chunk {clone['chunk']} upload failed after 10 retries: {last_err}")

        async with aiohttp.ClientSession() as session:
            await asyncio.gather(*[upload_chunk() for _ in range(tasks)])

    def submit(self, submit_api: Optional[str] = 'web'):
        if not self.video.title:
            self.video.title = self.video.videos[0]["title"]
        self.__session.get('https://member.bilibili.com/x/geetest/pre/add', timeout=5)

        if submit_api is None:
            total_info = self.__session.get('https://api.bilibili.com/x/space/myinfo', timeout=15).json()
            if total_info.get('data') is None:
                logger.error(total_info)
            total_info = total_info.get('data')
            if total_info['level'] > 3 and total_info['follower'] > 1000:
                user_weight = 2
            else:
                user_weight = 1
            logger.info(f'用户权重: {user_weight}')
            submit_api = 'web'
        if submit_api in ('app', 'b-cut-android'):
            logger.warning(f"bili_web 插件仅支持 web 接口提交，忽略 submit_api={submit_api!r} 并回退到 web")
            submit_api = 'web'
        ret = None
        if submit_api == 'web':
            ret = self.submit_web()
            if ret["code"] != 0:
                logger.error(f'网页端接口提交失败: {ret}')
                raise Exception(ret)
        if not ret:
            raise Exception(f'不存在的选项：{submit_api}')
        return ret

    def _build_submit_payload(self):
        payload = asdict(self.video)
        if payload.get('tid_v2') is None:
            payload.pop('tid_v2', None)
        raw_extra = payload.pop('extra_fields', '')
        parsed_extra = None
        if isinstance(raw_extra, str) and raw_extra.strip():
            try:
                parsed = json.loads(raw_extra)
                if isinstance(parsed, dict):
                    parsed_extra = parsed
            except json.JSONDecodeError:
                logger.warning('忽略无法解析的 extra_fields: %r', raw_extra)
        elif isinstance(raw_extra, dict):
            parsed_extra = raw_extra
        if parsed_extra:
            for k, v in parsed_extra.items():
                if k not in payload or (k == 'is_only_self' and not payload[k]):
                    payload[k] = v
        return payload

    def submit_web(self):
        logger.info('使用网页端api提交')
        return self.__session.post(f'https://member.bilibili.com/x/vu/web/add?csrf={self.__bili_jct}', timeout=5,
                                   json=self._build_submit_payload()).json()

    def submit_client(self):
        logger.info('使用客户端api端提交')
        if not self.access_token:
            if self.account is None:
                raise RuntimeError("Access token is required, but account and access_token does not exist!")
            self.login_by_password(**self.account)
            self.store()
        while True:
            ret = self.__session.post(f'https://member.bilibili.com/x/vu/client/add?access_key={self.access_token}',
                                      timeout=5, json=asdict(self.video)).json()
            if ret['code'] == -101:
                logger.info(f'刷新token{ret}')
                self.login_by_password(**config['user']['account'])
                self.store()
                continue
            return ret

    def cover_up(self, img: str):
        """
        :param img: img path or stream
        :return: img URL
        """
        from PIL import Image
        from io import BytesIO

        with Image.open(img) as im:
            # 宽和高,需要16：10
            xsize, ysize = im.size
            if xsize / ysize > 1.6:
                delta = xsize - ysize * 1.6
                region = im.crop((delta / 2, 0, xsize - delta / 2, ysize))
            else:
                delta = ysize - xsize * 10 / 16
                region = im.crop((0, delta / 2, xsize, ysize - delta / 2))
            buffered = BytesIO()
            region.save(buffered, format=im.format)
        r = self.__session.post(
            url='https://member.bilibili.com/x/vu/web/cover/up',
            data={
                'cover': b'data:image/jpeg;base64,' + (base64.b64encode(buffered.getvalue())),
                'csrf': self.__bili_jct
            }, timeout=30
        )
        buffered.close()
        res = r.json()
        if res.get('data') is None:
            raise Exception(res)
        return res['data']['url']

    def get_tags(self, upvideo, typeid="", desc="", cover="", groupid=1, vfea=""):
        """
        上传视频后获得推荐标签
        :param vfea:
        :param groupid:
        :param typeid:
        :param desc:
        :param cover:
        :param upvideo:
        :return: 返回官方推荐的tag
        """
        url = f'https://member.bilibili.com/x/web/archive/tags?' \
              f'typeid={typeid}&title={quote(upvideo["title"])}&filename=filename&desc={desc}&cover={cover}' \
              f'&groupid={groupid}&vfea={vfea}'
        return self.__session.get(url=url, timeout=5).json()

    # ==================== 合集(SEASON)相关 ====================
    # B站"新版合集"(SEASON) 的相关接口，支持：
    #   - 列出已有合集
    #   - 获取视频信息
    #   - 将视频添加到合集
    #
    # 使用流程：上传视频后添加到合集
    #   1. seasons = bili.list_seasons()  # 获取合集列表，找到 season_id 和 section_id
    #   2. 上传视频，获取 aid
    #   3. bili.add_to_season(section_id, [{...}])  # 添加到合集

    def list_seasons(self, pn=1, ps=30):
        """
        获取用户的合集列表

        返回示例::

            {
                'seasons': [{
                    'season': {'id': 7320255, 'title': '我的合集', ...},
                    'sections': {'sections': [{'id': 8081933, 'title': '正片', ...}]}
                }, ...],
                'page': {'pn': 1, 'ps': 30, 'total': 5}
            }

        获取 section_id 的方式：
        ``data['seasons'][0]['sections']['sections'][0]['id']``

        :param pn: 页码，从1开始
        :param ps: 每页数量，默认30
        :return: 含 seasons 列表和分页信息的 dict
        """
        r = self.__session.get(
            'https://member.bilibili.com/x2/creative/web/seasons',
            params={'pn': pn, 'ps': ps, 'order': 'mtime', 'sort': 'desc', 'draft': 1},
            timeout=10
        ).json()
        if r['code'] != 0:
            raise Exception(r)
        return r['data']

    def get_archive_episode_info(self, aid, fallback_title: str = '', max_attempts: int = 12, interval: float = 5):
        """
        通过创作中心稿件列表接口按 aid 轮询获取刚投稿视频的 cid 和标题（支持转码/审核中的稿件）。
        避免刚投稿后直接调用公开接口 x/web-interface/view 返回 -404。
        """
        target_aid = int(aid)
        for attempt in range(max_attempts):
            try:
                arc_list = self.__session.get(
                    'https://member.bilibili.com/x/web/archives',
                    params={'pn': 1, 'ps': 20, 'status': 'is_pubing,pubed,not_pubed'},
                    timeout=10,
                ).json()
            except Exception as exc:
                logger.warning(f"查询创作中心稿件列表异常(attempt={attempt + 1}/{max_attempts}): {exc}")
                arc_list = {}

            if isinstance(arc_list, dict) and arc_list.get('code') == 0:
                archives = (arc_list.get('data') or {}).get('arc_audits') or []
                for entry in archives:
                    if not isinstance(entry, dict):
                        continue
                    archive_info = entry.get('Archive') or {}
                    entry_aid = archive_info.get('aid')
                    try:
                        matched = entry_aid is not None and int(entry_aid) == target_aid
                    except (TypeError, ValueError):
                        matched = False
                    if not matched:
                        continue

                    cid_list = entry.get('cid_list') or []
                    videos = entry.get('Videos') or []
                    cid = None
                    if cid_list:
                        cid = cid_list[0]
                    elif videos and isinstance(videos[0], dict):
                        cid = videos[0].get('cid')

                    if cid:
                        return {
                            'aid': target_aid,
                            'cid': cid,
                            'title': archive_info.get('title') or fallback_title,
                        }
                    logger.debug(
                        f"稿件 aid={target_aid} 已出现在创作中心列表但暂未分配 cid，等待重试 ({attempt + 1}/{max_attempts})"
                    )
                    break

            if attempt + 1 < max_attempts:
                time.sleep(interval)

        # 轮询未命中时兜底尝试一次公开视频接口
        info = self.get_video_info(target_aid)
        return {
            'aid': target_aid,
            'cid': info['pages'][0]['cid'],
            'title': info.get('title') or fallback_title,
        }

    def get_video_info(self, aid):
        """
        获取视频信息（标题、cid 等），添加到合集前需要获取

        :param aid: 视频AV号（纯数字）
        :return: 视频信息 dict，含 title, pages[0].cid 等
        """
        r = self.__session.get(
            'https://api.bilibili.com/x/web-interface/view',
            params={'aid': aid}, timeout=10
        ).json()
        if r['code'] != 0:
            raise Exception(r)
        return r['data']

    def add_to_season(self, section_id, episodes):
        """
        将视频添加到合集（新版合集/SEASON）

        添加单个视频的典型用法::

            info = bili.get_video_info(aid)
            bili.add_to_season(section_id, [{
                'aid': aid,
                'cid': info['pages'][0]['cid'],
                'title': info['title'],
                'charging_pay': 0,
            }])

        可以一次添加多个视频，传入 episode dict 列表即可。

        :param section_id: 节ID，通过 list_seasons() 获取
        :param episodes: 视频列表，每项需含 aid, cid, title, charging_pay
        :return: API 返回的 JSON
        :raises Exception: API 返回 code != 0 时抛出
        """
        r = self.__session.post(
            f'https://member.bilibili.com/x2/creative/web/season/section/episodes/add'
            f'?csrf={self.__bili_jct}',
            json={
                'sectionId': section_id,
                'episodes': episodes,
                'csrf': self.__bili_jct,
            },
            headers={
                'Content-Type': 'application/json; charset=UTF-8',
                'Origin': 'https://member.bilibili.com',
                'Referer': 'https://member.bilibili.com/platform/upload-manager/article',
            },
            timeout=10
        ).json()
        if r['code'] != 0:
            raise Exception(r)
        return r

    def __enter__(self):
        return self

    def __exit__(self, e_t, e_v, t_b):
        self.close()

    def close(self):
        """Closes all adapters and as such the session"""
        self.__session.close()


@dataclass
class Data:
    """
    cover: 封面图片，可由recovers方法得到视频的帧截图
    """
    copyright: int = 2
    source: str = ''
    tid: int = 21
    cover: str = ''
    title: str = ''
    desc_format_id: int = 0
    desc: str = ''
    dynamic: str = ''
    subtitle: dict = field(init=False)
    tag: Union[list, str] = ''
    videos: list = field(default_factory=list)
    dtime: Any = None
    dolby: int = 0
    lossless_music: int = 0
    no_reprint: int = 0
    is_only_self: int = 0
    charging_pay: int = 0
    extra_fields: Union[str, dict] = ''
    up_close_reply: bool = False
    up_selection_reply: bool = False
    up_close_danmu: bool = False
    open_subtitle: InitVar[bool] = False
    tid_v2: Optional[int] = None

    # interactive: int = 0

    def __post_init__(self, open_subtitle):
        self.subtitle = {"open": int(open_subtitle), "lan": ""}
        if self.dtime and self.dtime - int(time.time()) <= 7200:
            self.dtime = None
        if isinstance(self.tag, list):
            self.tag = ','.join(self.tag)

    def delay_time(self, dtime: int):
        """设置延时发布时间，距离提交大于2小时，格式为10位时间戳"""
        if dtime - int(time.time()) > 7200:
            self.dtime = dtime

    def set_tag(self, tag: list):
        """设置标签，tag为数组"""
        self.tag = ','.join(tag)

    def append(self, video):
        self.videos.append(video)
