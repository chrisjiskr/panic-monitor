"""手机端推送模块 - 支持 Bark / Telegram / 飞书（Lark）Webhook。

配置方式：复制 notify.local.yaml.example 为 notify.local.yaml，
填入任意一个或多个渠道的参数即可生效（也支持直接通过环境变量传入）。

测试推送：
  .venv/bin/python scripts/notify_mobile.py --test
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parent.parent
CFG_FILE = ROOT / "notify.local.yaml"

log = logging.getLogger(__name__)


def load_notify_config(path: Path = CFG_FILE) -> dict:
    main_cfg = {}
    main_path = ROOT / "config.yaml"
    if main_path.exists():
        main_cfg = (yaml.safe_load(main_path.read_text(encoding="utf-8")) or {}).get("notifications") or {}
    local_cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {} if path.exists() else {}

    def _get(section: str, key: str, env_key: str) -> str:
        val = (
            (local_cfg.get(section) or {}).get(key)
            or (main_cfg.get(section) or {}).get(key)
            or os.environ.get(env_key)
            or ""
        )
        return str(val).strip()

    return {
        "bark_url": _get("bark", "url", "BARK_URL"),
        "tg_token": _get("telegram", "bot_token", "TG_BOT_TOKEN"),
        "tg_chat_id": _get("telegram", "chat_id", "TG_CHAT_ID"),
        "feishu_webhook": _get("feishu", "webhook", "FEISHU_WEBHOOK"),
    }


def post_bark(url: str, title: str, body: str, urgent: bool = False, message_id: str | None = None) -> requests.Response:
    payload = {
        "title": title,
        "body": body,
        "group": "Panic LEAPS",
        "level": "timeSensitive" if urgent else "active",
    }
    if message_id:
        payload["id"] = message_id
    return requests.post(url.rstrip("/"), json=payload, timeout=10, allow_redirects=message_id is None)


def post_telegram(token: str, chat_id: str, title: str, body: str, *, follow_redirects: bool = True) -> requests.Response:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": f"{title}\n{body}",
    }
    return requests.post(url, json=payload, timeout=10, allow_redirects=follow_redirects)


def post_feishu(webhook: str, title: str, body: str, *, follow_redirects: bool = True) -> requests.Response:
    payload = {
        "msg_type": "text",
        "content": {"text": f"{title}\n{body}"},
    }
    return requests.post(webhook, json=payload, timeout=10, allow_redirects=follow_redirects)


def send_bark(url: str, title: str, body: str, urgent: bool = False) -> bool:
    post_bark(url, title, body, urgent).raise_for_status()
    return True


def send_telegram(token: str, chat_id: str, title: str, body: str) -> bool:
    post_telegram(token, chat_id, title, body).raise_for_status()
    return True


def send_feishu(webhook: str, title: str, body: str) -> bool:
    post_feishu(webhook, title, body).raise_for_status()
    return True


def send_all(title: str, body: str, urgent: bool = False) -> list[str]:
    cfg = load_notify_config()
    sent: list[str] = []

    if cfg["bark_url"]:
        try:
            send_bark(cfg["bark_url"], title, body, urgent=urgent)
            sent.append("bark")
        except Exception as e:
            log.warning("Bark 推送失败: %s", e)

    if cfg["tg_token"] and cfg["tg_chat_id"]:
        try:
            send_telegram(cfg["tg_token"], cfg["tg_chat_id"], title, body)
            sent.append("telegram")
        except Exception as e:
            log.warning("Telegram 推送失败: %s", e)

    if cfg["feishu_webhook"]:
        try:
            send_feishu(cfg["feishu_webhook"], title, body)
            sent.append("feishu")
        except Exception as e:
            log.warning("飞书推送失败: %s", e)

    return sent


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--title", default="Panic LEAPS")
    p.add_argument("--body", default="")
    p.add_argument("--urgent", action="store_true")
    p.add_argument("--test", action="store_true", help="发送一条测试推送验证配置")
    args = p.parse_args()

    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")

    if args.test:
        title = "Panic LEAPS 测试通知"
        body = "手机推送通道已打通（后续仅在恐慌升级或全部过滤通过时触发）"
        sent = send_all(title, body, urgent=False)
        if not sent:
            print(f"未检测到已配置的推送渠道，请先复制 notify.local.yaml.example 为 {CFG_FILE.name} 并填入参数。")
            return 1
        print(f"测试推送已发送: {', '.join(sent)}")
        return 0

    sent = send_all(args.title, args.body, urgent=args.urgent)
    if sent:
        print(f"MOBILE_SENT={','.join(sent)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
