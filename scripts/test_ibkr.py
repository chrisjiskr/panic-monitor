"""测试 IBKR 连接 - 拿账户摘要 + 持仓 + open orders。

跑前确保 IB Gateway / TWS 已启动 + 已登录 + API 已开。
默认连 IB Gateway paper port (4002)。
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.broker import Broker  # noqa: E402


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--client", default="gateway", choices=["gateway", "tws"])
    p.add_argument("--mode", default="paper", choices=["paper", "live"])
    p.add_argument("--client-id", type=int, default=1)
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    print(f"连接 IBKR {args.client} {args.mode} (port {Broker(mode=args.mode, client=args.client).port})")
    print()
    try:
        with Broker(mode=args.mode, client=args.client, client_id=args.client_id) as b:
            print(f"实际模式: {b.mode.upper()}")
            print()
            print("=== 账户摘要 ===")
            for k, v in sorted(b.get_account_summary().items()):
                print(f"  {k:<25} {v}")
            print()
            print("=== 持仓 ===")
            positions = b.get_positions()
            if not positions:
                print("  (无持仓)")
            for p_ in positions:
                print(f"  {p_['symbol']:<6} qty={p_['qty']:>10}  avg=${p_['avg_cost']:.2f}  {p_['exchange']}")
            print()
            print("=== 未成交挂单 ===")
            orders = b.get_open_orders()
            if not orders:
                print("  (无)")
            for o in orders:
                print(f"  #{o['order_id']:<6} {o['action']:<4} {o['symbol']:<6} {o['qty']} @ ${o['price']:.2f}  [{o['status']}]")
        print("\n连接 OK")
        return 0
    except ConnectionRefusedError:
        print("\n!! ConnectionRefused - Gateway / TWS 没在监听")
        print("   检查：1) Gateway 已启动并登录")
        print("        2) Configure → API → Settings 勾选 Enable ActiveX and Socket Clients")
        print(f"        3) Socket Port = {Broker(mode=args.mode, client=args.client).port}")
        return 1
    except TimeoutError:
        print("\n!! Timeout - API 端口能连但没响应")
        print("   检查：API 设置里 Trusted IPs 加 127.0.0.1，重启 Gateway")
        return 1


if __name__ == "__main__":
    sys.exit(main())
