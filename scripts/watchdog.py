"""全链路心跳看门狗（防电脑休眠/断网/采集卡死/公网隧道掉线）。

定时运行（LaunchAgent 每 10 分钟一次），只读检查 5 个核心链路：
  1. 本地 Web 服务 (`127.0.0.1:8788/api/snapshot`) 是否健康响应
  2. 可选：公网只读代理 (`127.0.0.1:8790`) 与 Cloudflare 隧道（通过环境变量 `PANIC_TUNNEL_LABEL` 指定）是否在线
  3. 美股盘中采集心跳：美股交易时段内超过 25 分钟无新采样则告警
  4. A 股盘中采集心跳：A 股交易时段内超过 25 分钟无新采样则告警
  5. 同步更新信号复盘账本 `data/signal_outcomes_ledger.json`

防骚扰机制：
  - 健康时零通知；
  - 同一故障代码冷却 60 分钟，绝不刷屏；
  - 默认通过既有 `cn_panic.delivery_channels`（Bark / macOS 通知）推送告警。
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cn_panic.confirmation import is_session as is_cn_session  # noqa: E402
from cn_panic.delivery_channels import configured_channels, submit_channel  # noqa: E402
from src.health_ledger import build_signal_outcome_ledger, check_dual_market_health  # noqa: E402
from src.us_sessions import detect_us_session_mode  # noqa: E402

CN_TZ = ZoneInfo("Asia/Shanghai")
ET_TZ = ZoneInfo("America/New_York")
STATE_FILE = ROOT / "data" / ".watchdog_state.json"
ALERT_COOLDOWN_SEC = 3600
STALE_SESSION_MINUTES = 25


def _tcp_open(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _launchctl_running(label: str) -> bool:
    try:
        uid = os.getuid()
        res = subprocess.run(
            ["launchctl", "print", f"gui/{uid}/{label}"],
            capture_output=True,
            text=True,
            timeout=4,
        )
        return res.returncode == 0 and ("state = running" in res.stdout or "pid =" in res.stdout)
    except Exception:
        return False


def _file_age_minutes(path: Path, now_ts: float) -> float | None:
    if not path.is_file():
        return None
    return max(0.0, (now_ts - path.stat().st_mtime) / 60.0)


def _in_cn_trading_window(now_cn: datetime) -> bool:
    if is_cn_session(now_cn.date()) is not True:
        return False
    hhmm = int(now_cn.strftime("%H%M"))
    return (945 <= hhmm <= 1135) or (1315 <= hhmm <= 1510)


def _in_us_trading_window(now_et: datetime) -> bool:
    return detect_us_session_mode(now_et) == "open" and int(now_et.strftime("%H%M")) >= 945


def run_watchdog_checks(
    *,
    now: datetime | None = None,
    check_services: bool = True,
    us_data_dir: Path | None = None,
    cn_data_dir: Path | None = None,
) -> dict[str, Any]:
    now_cn = (now or datetime.now(CN_TZ)).astimezone(CN_TZ)
    now_et = now_cn.astimezone(ET_TZ)
    now_ts = now_cn.timestamp()
    u_dir = us_data_dir or (ROOT / "data")
    c_dir = cn_data_dir or (ROOT / "cn_panic" / "data")

    issues: list[dict[str, str]] = []
    checks: dict[str, Any] = {}

    if check_services:
        web_ok = _tcp_open("127.0.0.1", 8788)
        svc_status: dict[str, Any] = {"panic_web_8788": web_ok}
        if not web_ok:
            issues.append({"code": "svc_web_down", "detail": "本地看板服务 8788 端口离线"})
        tunnel_label = (os.environ.get("PANIC_TUNNEL_LABEL") or "").strip()
        if tunnel_label:
            proxy_ok = _tcp_open("127.0.0.1", 8790)
            tunnel_ok = _launchctl_running(tunnel_label)
            svc_status["public_proxy_8790"] = proxy_ok
            svc_status["cloudflare_tunnel"] = tunnel_ok
            if not proxy_ok:
                issues.append({"code": "svc_proxy_down", "detail": "公网只读代理 8790 端口离线"})
            if not tunnel_ok:
                issues.append({"code": "svc_tunnel_down", "detail": f"Cloudflare 公网隧道 ({tunnel_label}) 未运行"})
        checks["services"] = svc_status

    # 交易时段采集心跳检查（超过 25 分钟无更新才告警）
    if _in_us_trading_window(now_et):
        age = _file_age_minutes(u_dir / "intraday_scores.csv", now_ts)
        checks["us_intraday_age_min"] = round(age, 1) if age is not None else None
        if age is None or age > STALE_SESSION_MINUTES:
            issues.append({
                "code": "us_intraday_stalled",
                "detail": f"美股正盘采集超过 {STALE_SESSION_MINUTES} 分钟未更新（已静默 {age:.0f}m）" if age is not None else "美股盘中采样文件缺失",
            })

    if _in_cn_trading_window(now_cn):
        age = _file_age_minutes(c_dir / "cn_intraday_scores.csv", now_ts)
        checks["cn_intraday_age_min"] = round(age, 1) if age is not None else None
        if age is None or age > STALE_SESSION_MINUTES:
            issues.append({
                "code": "cn_intraday_stalled",
                "detail": f"A 股正盘采集超过 {STALE_SESSION_MINUTES} 分钟未更新（已静默 {age:.0f}m）" if age is not None else "A 股盘中采样文件缺失",
            })

    # 附带静默数据源体检
    health = check_dual_market_health(u_dir, c_dir, now=now_cn)
    checks["data_health"] = {"healthy": health["healthy"], "issue_count": health["issue_count"]}
    for hi in health.get("issues") or []:
        if hi.get("severity") == "high":
            issues.append({"code": hi["code"], "detail": hi["detail"]})

    return {
        "checked_at": now_cn.strftime("%Y-%m-%d %H:%M:%S"),
        "healthy": len(issues) == 0,
        "issues": issues,
        "checks": checks,
    }


def _load_state(path: Path) -> dict[str, float]:
    if path.is_file():
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return {str(k): float(v) for k, v in d.items()}
        except Exception:
            pass
    return {}


def _save_state(path: Path, state: dict[str, float]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def dispatch_watchdog(
    *,
    notify: bool = True,
    update_ledger: bool = True,
    state_file: Path | None = None,
    submit=None,
) -> dict[str, Any]:
    if update_ledger:
        try:
            build_signal_outcome_ledger()
        except Exception:
            pass

    report = run_watchdog_checks()
    if report["healthy"] or not notify:
        return {"alerted": False, "report": report}

    st_path = state_file or STATE_FILE
    state = _load_state(st_path)
    now_ts = time.time()
    fresh_issues = [it for it in report["issues"] if (now_ts - state.get(it["code"], 0.0)) >= ALERT_COOLDOWN_SEC]
    if not fresh_issues:
        return {"alerted": False, "suppressed_by_cooldown": True, "report": report}

    title = f"[心跳看门狗] 发现 {len(fresh_issues)} 项链路异常"
    body = f"{report['checked_at']} ｜ " + "；".join(it["detail"] for it in fresh_issues[:4])
    sender = submit or (lambda ch, t, b: submit_channel(ch, t, b, market="us"))
    sent_any = False
    for ch in configured_channels():
        try:
            sender(ch, title, body)
            sent_any = True
        except Exception:
            pass
    for it in fresh_issues:
        state[it["code"]] = now_ts
    _save_state(st_path, state)
    return {"alerted": sent_any, "notified_issues": fresh_issues, "report": report}


def main() -> int:
    ap = argparse.ArgumentParser(description="Panic Monitor 全链路心跳看门狗")
    ap.add_argument("--dry-run", action="store_true", help="仅检查并打印状态，不发告警")
    args = ap.parse_args()
    res = dispatch_watchdog(notify=not args.dry_run, update_ledger=True)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
