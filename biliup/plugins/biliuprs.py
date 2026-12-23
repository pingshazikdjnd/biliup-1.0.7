import json
import multiprocessing as mp
import threading
import time

import requests.utils
import stream_gears

from typing import List, Optional, Union
from . import SubmitOption
from ..engine import Plugin
from ..engine.upload import UploadBase, logger


_UPLOAD_LINE_ATTRS = {
    'bda': 'Bda',
    'bda2': 'Bda2',
    'qn': 'Qn',
    'tx': 'Tx',
    'txa': 'Txa',
    'bldsa': 'Bldsa',
    'alia': 'Alia',
    'cnbldsa': 'Cnbldsa',
    'andsa': 'Andsa',
    'atdsa': 'Atdsa',
    'cnbd': 'Cnbd',
    'anbd': 'Anbd',
    'atbd': 'Atbd',
    'cntx': 'Cntx',
    'antx': 'Antx',
    'attx': 'Attx',
    'estx': 'Estx',
    'akbd': 'Akbd',
}


@Plugin.upload(platform="biliup-rs")
class BiliWeb(UploadBase):
    def __init__(
            self, principal, data, submit_api: Optional[Union[SubmitOption, str]] = None,
            copyright=2, postprocessor=None, dtime=None,
            dynamic='', lines='AUTO', threads=3, tid=122, tags=None, cover_path=None, description='',
            dolby=0, hires=0, no_reprint=0, is_only_self=0, charging_pay=0, credits=None,
            user_cookie='cookies.json', copyright_source=None, extra_fields="", section_id=None,
            up_close_reply=0, up_selection_reply=0, up_close_danmu=0, tid_v2=None
    ):
        super().__init__(principal, data, persistence_path='bili.cookie', postprocessor=postprocessor)
        self.section_id = section_id
        if tags is None:
            tags = []
        else:
            streamer_name = str(self.data.get('name', ''))
            tags = [str(tag).replace('{streamer}', streamer_name) for tag in tags]
        self.lines = lines
        self.submit_api = submit_api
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
        self.dtime = dtime
        self.dolby = dolby
        self.hires = hires
        self.no_reprint = no_reprint
        self.is_only_self = is_only_self
        self.charging_pay = charging_pay
        self.up_close_reply = bool(up_close_reply)
        self.up_selection_reply = bool(up_selection_reply)
        self.up_close_danmu = bool(up_close_danmu)
        self.user_cookie = user_cookie
        self.copyright_source = copyright_source

        if 'extra_fields' in data:
            self.extra_fields = data.get('extra_fields', '')
        else:
            self.extra_fields = extra_fields

    def upload(self, file_list: List[UploadBase.FileInfo]) -> List[UploadBase.FileInfo]:
        if self.credits:
            desc_v2 = self.creditsToDesc_v2()
        else:
            desc_v2 = [{
                "raw_text": self.desc,
                "biz_id": "",
                "type": 1
            }]

        ex_parent_conn, ex_child_conn = mp.Pipe()
        child_conn_closed = False
        reader_thread = None
        pipe_err = None
        has_pipe_err = False
        upload_result = None
        try:
            upload_args = {
                "ex_conn": ex_child_conn,
                "lines": self.lines,
                "submit": self.submit_api,
                "video_path": [file.video for file in file_list],
                "cookie_file": self.user_cookie,
                "title": self.data["format_title"][:80],
                "tid": self.tid,
                "tag": ','.join(self.tags),
                "copyright": self.copyright,
                "source": self.copyright_source if self.copyright_source else (self.data.get("url") or ""),
                "desc": self.desc,
                "dynamic": self.dynamic,
                "cover": self.cover_path if self.cover_path is not None else "",
                "dolby": self.dolby,
                "lossless_music": self.hires,
                "no_reprint": self.no_reprint,
                "charging_pay": self.charging_pay,
                "up_close_reply": self.up_close_reply,
                "up_selection_reply": self.up_selection_reply,
                "up_close_danmu": self.up_close_danmu,
                "limit": self.threads,
                "desc_v2": desc_v2,
                "extra_fields": self.extra_fields,
                "dtime": int(time.time() + self.dtime) if self.dtime else None,
            }
            if self.tid_v2 is not None:
                upload_args["tid_v2"] = self.tid_v2

            upload_process = mp.get_context('spawn').Process(target=stream_gears_upload, daemon=True, kwargs=upload_args)
            upload_process.start()
            is_real_process = isinstance(upload_process, mp.process.BaseProcess)
            if is_real_process:
                try:
                    ex_child_conn.close()
                except Exception:
                    pass
                finally:
                    child_conn_closed = True

                def _drain_pipe():
                    nonlocal pipe_err, has_pipe_err, upload_result
                    while True:
                        try:
                            msg = ex_parent_conn.recv()
                        except (EOFError, OSError):
                            break
                        except Exception:
                            break
                        if isinstance(msg, dict) and msg.get("ok") is True:
                            upload_result = msg.get("result")
                        elif not has_pipe_err:
                            pipe_err = msg
                            has_pipe_err = True

                reader_thread = threading.Thread(target=_drain_pipe, daemon=True)
                reader_thread.start()

            upload_process.join()
            if reader_thread is not None:
                reader_thread.join(timeout=5)

            if not is_real_process:
                try:
                    while ex_parent_conn.poll():
                        msg = ex_parent_conn.recv()
                        if isinstance(msg, dict) and msg.get("ok") is True:
                            upload_result = msg.get("result")
                        elif not has_pipe_err:
                            pipe_err = msg
                            has_pipe_err = True
                except Exception:
                    pass

            if upload_process.exitcode != 0:
                err = pipe_err if has_pipe_err else None
                if err:
                    raise RuntimeError(f"上传子进程异常退出 (exitcode: {upload_process.exitcode}): {err}")
                else:
                    raise RuntimeError(f"上传子进程异常退出 (exitcode: {upload_process.exitcode})")
            if has_pipe_err:
                raise RuntimeError(pipe_err)
        finally:
            try:
                ex_parent_conn.close()
            except Exception:
                pass
            if not child_conn_closed:
                try:
                    ex_child_conn.close()
                except Exception:
                    pass

        logger.info(f"上传成功: {self.principal}")

        if self.section_id:
            try:
                aid = upload_result.get("aid") if isinstance(upload_result, dict) else None
                if not aid:
                    logger.warning(f"提交成功但未获取到aid，无法添加到合集(section_id={self.section_id}): {upload_result}")
                else:
                    from .bili_webup import BiliBili, Data
                    video_data = Data()
                    target_title = self.data["format_title"][:80]
                    with BiliBili(video_data) as bili:
                        with open(self.user_cookie, encoding='utf-8') as f:
                            cookie_data = json.load(f)
                        cookies_dict = {
                            c["name"]: c["value"]
                            for c in cookie_data.get("cookie_info", {}).get("cookies", [])
                        }
                        requests.utils.add_dict_to_cookiejar(bili._BiliBili__session.cookies, cookies_dict)
                        bili._BiliBili__bili_jct = cookies_dict.get("bili_jct")

                        ep_info = bili.get_archive_episode_info(aid, fallback_title=target_title)
                        res = bili.add_to_season(self.section_id, [{
                            'aid': ep_info['aid'],
                            'cid': ep_info['cid'],
                            'title': ep_info['title'],
                            'charging_pay': 0,
                        }])
                        logger.info(f"已添加到合集(section_id={self.section_id}, aid={ep_info['aid']}): {res}")
            except Exception as e:
                logger.error(f"添加到合集失败(section_id={self.section_id}): {e}")

        return file_list

    def creditsToDesc_v2(self):
        desc_v2 = []
        desc_v2_tmp = self.desc
        for credit in self.credits:
            try:
                num = desc_v2_tmp.index("@credit")
                desc_v2.append({
                    "raw_text": " " + desc_v2_tmp[:num],
                    "biz_id": "",
                    "type": 1
                })
                desc_v2.append({
                    "raw_text": credit["username"],
                    "biz_id": str(credit["uid"]),
                    "type": 2
                })
                self.desc = self.desc.replace(
                    "@credit", "@" + credit["username"] + "  ", 1)
                desc_v2_tmp = desc_v2_tmp[num + 7:]
            except ValueError:
                logger.error('简介中的@credit占位符少于credits的数量,替换失败')
                break
        desc_v2.append({
            "raw_text": " " + desc_v2_tmp,
            "biz_id": "",
            "type": 1
        })
        desc_v2[0]["raw_text"] = desc_v2[0]["raw_text"][1:]  # 开头空格会导致识别简介过长
        return desc_v2


def stream_gears_upload(ex_conn, lines, *args, **kwargs):
    try:
        attr_name = _UPLOAD_LINE_ATTRS.get(lines)
        if attr_name and hasattr(stream_gears.UploadLine, attr_name):
            kwargs['line'] = getattr(stream_gears.UploadLine, attr_name)

        result = stream_gears.upload(*args, **kwargs)
        if isinstance(result, dict):
            try:
                ex_conn.send({"ok": True, "result": result})
            except Exception:
                pass
    except Exception as e:
        try:
            err_msg = str(e) or type(e).__name__
            ex_conn.send(err_msg[:8192])
        except Exception:
            pass
    finally:
        try:
            ex_conn.close()
        except Exception:
            pass
