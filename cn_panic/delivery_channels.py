"""A 股通知的渠道应答。已提交表示渠道服务接收。"""
import hashlib
import logging
import subprocess

import requests
import yaml
from urllib3.exceptions import MaxRetryError, NewConnectionError

from scripts import notify_mobile


def configured_channels():
    channels = {"desktop": None}
    try:
        cfg = notify_mobile.load_notify_config()
    except (OSError, ValueError, AttributeError, yaml.YAMLError):
        channels["mobile_config"] = None
        return channels
    if cfg["bark_url"]:
        channels["bark"] = cfg["bark_url"]
    if cfg["tg_token"] and cfg["tg_chat_id"]:
        channels["telegram"] = (cfg["tg_token"], cfg["tg_chat_id"])
    if cfg["feishu_webhook"]:
        channels["feishu"] = cfg["feishu_webhook"]
    return channels


def _desktop(title, body, urgent, market="cn"):
    banner, alert = ("Panic Monitor", "美股恐慌警报") if market == "us" else ("A 股监控", "A 股警报")
    try:
        result = subprocess.run(
            ["osascript", "-e", "on run {t, m}",
             "-e", f'display notification m with title "{banner}" subtitle t sound name "Glass"',
             "-e", "end run", "--", title, body], timeout=12, check=False,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return "unknown", "桌面通知等待超时，请核对通知中心"
    except OSError:
        return "retry", "无法启动桌面通知进程"
    if result.returncode != 0:
        return "retry", "桌面通知命令返回失败"
    if urgent:
        try:
            subprocess.Popen(
                ["osascript", "-e", "on run {t, m}", "-e",
                 f'display dialog (t & return & return & m) with title "{alert}" '
                 'buttons {"知道了"} default button "知道了" with icon caution giving up after 3600',
                 "-e", "end run", "--", title, body], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            logging.getLogger(__name__).warning("桌面通知已提交，紧急弹窗不可用")
    return "submitted", "桌面通知命令已接受"


def submit_channel(channel, target, title, body, urgent, *, event_id, market="cn"):
    if channel == "desktop":
        return _desktop(title, body, urgent, market)
    if not target:
        return "retry", "等待有效渠道配置"
    title = ("Panic Monitor - " if market == "us" else "A股 - ") + title
    try:
        if channel == "bark":
            collapse_id = hashlib.sha256((market + "-panic/" + event_id).encode()).hexdigest()
            response = notify_mobile.post_bark(target, title, body, urgent, message_id=collapse_id)
        elif channel == "telegram":
            response = notify_mobile.post_telegram(*target, title, body, follow_redirects=False)
        elif channel == "feishu":
            response = notify_mobile.post_feishu(target, title, body, follow_redirects=False)
        else:
            raise ValueError("未知手机通知渠道")
    except requests.ConnectTimeout:
        return "retry", "连接超时，请求尚未提交"
    except (requests.exceptions.MissingSchema, requests.exceptions.InvalidURL, requests.exceptions.InvalidSchema):
        return "retry", "渠道地址无效"
    except requests.ConnectionError as exc:
        reason = exc.args[0] if exc.args else None
        if isinstance(reason, MaxRetryError):
            reason = reason.reason
        if isinstance(reason, NewConnectionError):
            return "retry", "未能建立渠道连接，请求尚未提交"
        return "unknown", "连接中断，接收结果待核实"
    except requests.RequestException:
        return "unknown", "连接中断或回执超时，接收结果待核实"

    status = response.status_code
    if 400 <= status < 500 and status != 408:
        return "retry", f"渠道拒绝请求（HTTP {status}）"
    if not 200 <= status < 300:
        return "unknown", f"渠道返回 HTTP {status}，未取得明确回执"
    try:
        data = response.json()
    except ValueError:
        return "unknown", "渠道回执无法解析"
    if not isinstance(data, dict):
        return "unknown", "渠道回执缺少业务状态"
    if channel == "telegram":
        result = data.get("ok")
        accepted = result is True
        known = isinstance(result, bool)
    else:
        field = "code" if channel == "bark" or "code" in data else "StatusCode"
        result = data.get(field)
        known = isinstance(result, int) and not isinstance(result, bool)
        accepted = known and result == (200 if channel == "bark" else 0)
        if channel == "bark" and known and (result == 408 or result >= 500):
            return "unknown", "Bark 未能确认下游提交结果"
    if accepted:
        return "submitted", "渠道返回业务成功"
    if known:
        return "retry", "渠道返回业务拒绝"
    return "unknown", "渠道回执缺少业务状态"
