import logging
import re
import smtplib
import ssl
import threading
import time
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr
from typing import Callable, Optional

from biliup.config import config

logger = logging.getLogger('biliup')

_cooldown_lock = threading.Lock()
_cooldown_map = {}
DEFAULT_COOLDOWN_SECONDS = 1800  # 30 分钟防轰炸冷却


def clear_cooldown():
    """清理冷却状态（主要供测试使用）"""
    with _cooldown_lock:
        _cooldown_map.clear()


def is_notify_enabled_value(val) -> bool:
    if isinstance(val, str):
        return val.lower() in ('true', '1', 'yes', 'on')
    return bool(val)


def is_notify_enabled() -> bool:
    return is_notify_enabled_value(config.get('notify_email_enabled', False))


def parse_smtp_config(cfg: dict, *, strict_port: bool = False):
    """解析并校验 SMTP 配置，返回 (parsed_dict, missing_labels, port_error)。"""
    raw_host = cfg.get('notify_smtp_host')
    host = '' if raw_host is None else str(raw_host).strip()

    raw_port = cfg.get('notify_smtp_port', 465)
    port_error: Optional[str] = None
    if raw_port is None or (isinstance(raw_port, str) and not raw_port.strip()):
        port = 465
    elif isinstance(raw_port, bool):
        port = 465
        if strict_port:
            port_error = "SMTP 端口（notify_smtp_port）必须为 1~65535 之间的整数"
    else:
        try:
            if isinstance(raw_port, float) and not raw_port.is_integer():
                raise ValueError("non-integer float")
            port = int(raw_port)
            if not (1 <= port <= 65535):
                raise ValueError("port out of range")
        except (ValueError, TypeError):
            port = 465
            if strict_port:
                port_error = "SMTP 端口（notify_smtp_port）必须为 1~65535 之间的整数"

    raw_user = cfg.get('notify_smtp_user')
    user = '' if raw_user is None else str(raw_user).strip()
    raw_password = cfg.get('notify_smtp_pass')
    password = '' if raw_password is None else str(raw_password)
    raw_to_addr = cfg.get('notify_email_to')
    to_addr = '' if raw_to_addr is None else str(raw_to_addr).strip()
    recipients = [addr.strip() for addr in re.split(r'[,;]', to_addr) if addr.strip()]

    missing = []
    if not host:
        missing.append("SMTP 服务器地址（notify_smtp_host）")
    if not user:
        missing.append("SMTP 用户名/发件人邮箱（notify_smtp_user）")
    if not password:
        missing.append("SMTP 密码/授权码（notify_smtp_pass）")
    if not recipients:
        missing.append("收件人邮箱（notify_email_to）")

    return {
        'host': host,
        'port': port,
        'user': user,
        'password': password,
        'recipients': recipients,
    }, missing, port_error


def _deliver_email(
    host: str,
    port: int,
    user: str,
    password: str,
    recipients: list,
    title: str,
    content: str,
) -> dict:
    server: Optional[smtplib.SMTP] = None
    try:
        to_header = ', '.join(recipients)
        msg = MIMEText(content, 'plain', 'utf-8')
        msg['From'] = formataddr(('biliup', user))
        msg['To'] = to_header
        msg['Subject'] = Header(title, 'utf-8')

        ssl_context = ssl.create_default_context()
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, timeout=15, context=ssl_context)
        else:
            server = smtplib.SMTP(host, port, timeout=15)
            server.ehlo()
            server.starttls(context=ssl_context)
            server.ehlo()

        server.login(user, password)
        return server.sendmail(user, recipients, msg.as_string()) or {}
    finally:
        if server:
            try:
                server.quit()
            except Exception:
                pass


def send_test_email(cfg: Optional[dict] = None) -> dict:
    """同步发送测试邮件（绕过开关与冷却），用于配置联调验证。"""
    target_cfg = cfg if (isinstance(cfg, dict) and len(cfg) > 0) else config.data
    parsed, missing, port_error = parse_smtp_config(target_cfg, strict_port=True)
    if port_error:
        raise ValueError(port_error)
    if missing:
        raise ValueError(f"SMTP 配置不完整，请先填写：{'、'.join(missing)}")

    title = "biliup 邮件告警测试"
    content = (
        "这是一封来自 biliup 的测试邮件。\n"
        f"SMTP 服务器: {parsed['host']}:{parsed['port']}\n"
        f"发件人: {parsed['user']}\n"
        f"收件人: {', '.join(parsed['recipients'])}\n"
        "收到此邮件说明您的告警通知配置正确，可以正常发信。"
    )
    refused = _deliver_email(
        parsed['host'],
        parsed['port'],
        parsed['user'],
        parsed['password'],
        parsed['recipients'],
        title,
        content,
    )
    to_header = ', '.join(parsed['recipients'])
    if refused:
        logger.warning(f"测试邮件部分收件人被拒收: {refused}")
    logger.info(f"测试邮件发送成功: [{title}] -> {to_header}")
    return {'recipients': parsed['recipients'], 'refused': refused}


def _send_email_sync(
    title: str,
    content: str,
    streamer_name: str,
    error_type: str,
    cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS,
    on_failure: Optional[Callable[[], None]] = None,
) -> bool:
    if not is_notify_enabled():
        return False

    parsed, missing, _ = parse_smtp_config(config.data, strict_port=False)
    if missing:
        logger.warning(f"邮件告警已开启，但 SMTP 配置信息不完整，跳过发送（缺少：{'、'.join(missing)}）")
        return False

    host = parsed['host']
    port = parsed['port']
    user = parsed['user']
    password = parsed['password']
    recipients = parsed['recipients']

    key = (streamer_name or "global", error_type or "general")
    now = time.time()
    with _cooldown_lock:
        last_time = _cooldown_map.get(key, 0)
        if now - last_time < cooldown_seconds:
            logger.info(f"邮件告警 [{key[0]} - {key[1]}] 处于冷却期中，跳过发送 (剩余 {int(cooldown_seconds - (now - last_time))} 秒)")
            return False
        _cooldown_map[key] = now

    try:
        refused = _deliver_email(host, port, user, password, recipients, title, content)
        to_header = ', '.join(recipients)
        if refused:
            logger.warning(f"邮件告警部分收件人被拒收: {refused}")
        logger.info(f"邮件告警发送成功: [{title}] -> {to_header}")
        return True
    except Exception as e:
        logger.error(f"邮件告警发送异常: {e}")
        # 发送失败时重置冷却，以便后续重试
        with _cooldown_lock:
            _cooldown_map.pop(key, None)
        if on_failure is not None:
            try:
                on_failure()
            except Exception:
                logger.exception("邮件告警失败回调执行异常")
        return False


def send_notification(
    title: str,
    content: str,
    streamer_name: str = "",
    error_type: str = "",
    sync: bool = False,
    cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS,
    on_failure: Optional[Callable[[], None]] = None,
):
    """
    发送邮件告警通知
    :param title: 邮件标题
    :param content: 邮件正文
    :param streamer_name: 主播标识（用于冷却计算）
    :param error_type: 错误类型（用于冷却计算）
    :param sync: 是否同步发送（默认 False 异步，测试可设为 True）
    :param cooldown_seconds: 冷却秒数，默认 1800 秒（30分钟）
    :param on_failure: SMTP 发送失败（进入异常分支）时的可选回调
    """
    if not is_notify_enabled():
        return

    if sync:
        return _send_email_sync(
            title,
            content,
            streamer_name,
            error_type,
            cooldown_seconds,
            on_failure=on_failure,
        )
    else:
        thread = threading.Thread(
            target=_send_email_sync,
            args=(title, content, streamer_name, error_type, cooldown_seconds),
            kwargs={'on_failure': on_failure},
            daemon=True,
            name=f"NotifyThread-{streamer_name}-{error_type}"
        )
        thread.start()
