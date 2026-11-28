"""根据 panic_leaps 触发结果向 IBKR 挂 4 档分批 limit order。

默认 dry-run（只打印，不真挂）。要真挂 paper 单：--execute
要真挂 live 单：--execute + config.yaml live 三开关 + IBKR_LIVE_CONFIRM=YES

逻辑：
  1. 拉数据 + 打分（复用 run_daily 的 check_filters / build_playbook）
  2. 必须 entry_filters 全部 pass 才允许挂单
  3. 检查 IBKR 购买力是否足够，以及是否已有同标的未成交买单（防重复挂单）
  4. 挂 GTC limit orders（4 档 × N 个标的）
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.broker import Broker  # noqa: E402
from src.data import fetch_all, fetch_etf_quotes  # noqa: E402
from src.score import compute_panic_score, trigger_level  # noqa: E402
from scripts.run_daily import check_filters, build_playbook  # noqa: E402


def main() -> int:
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    bcfg = cfg.get("broker", {})

    p = argparse.ArgumentParser()
    p.add_argument("--execute", action="store_true",
                   help="真挂单（默认只 dry-run 打印）")
    p.add_argument("--mode", default=bcfg.get("mode", "paper"), choices=["paper", "live"])
    p.add_argument("--client", default=bcfg.get("client", "gateway"), choices=["gateway", "tws"])
    p.add_argument("--client-id", type=int, default=int(bcfg.get("client_id", 1)))
    p.add_argument("--force", action="store_true",
                   help="跳过 entry_filters 检查（仅用于测试连接 + 挂极端低价单）")
    p.add_argument("--allow-duplicates", action="store_true",
                   help="允许在已有同标的未成交买单时继续挂单")
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    # 1) 拉数据 + 打分
    print("拉数据 ...")
    metrics = fetch_all(
        drawdown_target=cfg.get("drawdown_target", "SPY"),
        tech_drawdown_target=cfg.get("tech_drawdown_target", "SOXX"),
    )
    score = compute_panic_score(metrics, cfg["weights"])
    level = trigger_level(score["total"], cfg["thresholds"])
    market_date = metrics["drawdown"].get("market_date")

    le_cfg = cfg.get("leveraged_etf", {})
    history_csv = ROOT / cfg["output"]["data_dir"] / cfg["output"]["history_file"]
    filt = check_filters(
        metrics,
        score,
        history_csv,
        le_cfg.get("entry_filters", {}),
        market_date=market_date,
    )

    print(f"恐慌分: {score['total']:.1f}  level: {level}  全部过滤通过: {filt['all_pass']}")

    if not filt["all_pass"] and not args.force:
        print("\n!! 入场过滤未全通过，不挂单 !!")
        print("   要强行测试挂单（仅用于验证 IBKR 连接），加 --force")
        return 1

    # 2) 拉 ETF 报价 + 生成 playbook
    etf_symbols = list(le_cfg.get("allocation", {}).keys())
    quotes = fetch_etf_quotes(etf_symbols)
    pb = build_playbook(metrics, cfg, quotes)

    if not pb.get("plan"):
        print("!! Playbook 为空")
        return 1

    print(f"\nPlaybook: 总账户 ${pb['account_size']:,}  弹药 ${pb['ammo_total']:,.0f}")
    for p_ in pb["plan"]:
        print(f"  {p_['symbol']}  现价 ${p_['ref_price']}  总仓 ${p_['total_dollars']:,.0f}")
        for e in p_["entries"]:
            cond = "立即" if e["trigger_pct_below_T1"] == 0 else f"-{int(e['trigger_pct_below_T1']*100)}%"
            print(f"    {e['name']:<14} {cond:<6} ${e['target_price']:>8} × {e['qty']:>4} = ${e['dollars']:>8,.0f}")

    # 3) 连 IBKR
    i_understand = bool(bcfg.get("i_understand_real_money", False))
    host = bcfg.get("host", "127.0.0.1")
    print(f"\n连 IBKR {args.client} {args.mode} ({host}) ...")

    try:
        with Broker(
            mode=args.mode,
            client=args.client,
            host=host,
            client_id=args.client_id,
            i_understand=i_understand,
        ) as b:
            if b.mode != args.mode:
                print(f"!! 实际模式被降级为 {b.mode.upper()}（live 三开关未全开）")

            # 防重复挂单检查
            target_syms = {p_["symbol"] for p_ in pb["plan"]}
            existing_buys = [
                o for o in b.get_open_orders()
                if o["symbol"] in target_syms and o["action"].upper() == "BUY"
            ]
            if existing_buys and not args.allow_duplicates:
                print(f"\n!! 检测到 {len(existing_buys)} 笔目标标的的未成交买单，已中止以防重复挂单：")
                for o in existing_buys:
                    print(f"   #{o['order_id']} {o['action']} {o['symbol']} {o['qty']} @ ${o['price']:.2f} [{o['status']}]")
                print("   若确认要追加挂单，请加 --allow-duplicates")
                return 1

            # 账户检查
            summary = b.get_account_summary()
            nl = float(summary.get("NetLiquidation", 0))
            bp = float(summary.get("BuyingPower", 0))
            print(f"  净值 ${nl:,.0f}   购买力 ${bp:,.0f}")

            total_dollars = sum(
                e["dollars"] for p_ in pb["plan"] for e in p_["entries"]
            )
            if total_dollars > bp * 0.95:
                print(f"!! 总下单 ${total_dollars:,.0f} 超过购买力 95% ${bp*0.95:,.0f}")
                return 1

            # 4) 挂单
            print(f"\n开始挂单 (dry_run={not args.execute}) ...")
            results = []
            for p_ in pb["plan"]:
                for e in p_["entries"]:
                    r = b.place_limit_order(
                        symbol=p_["symbol"],
                        action="BUY",
                        qty=e["qty"],
                        limit_price=e["target_price"],
                        tif="GTC",
                        dry_run=not args.execute,
                    )
                    results.append((p_["symbol"], e["name"], r))

            print("\n=== 挂单结果 ===")
            for sym, layer, r in results:
                print(f"  {sym:<6} {layer:<14} {r}")

            if args.execute:
                print("\n看 IBKR Gateway 的 Orders 标签 / 或下面命令:")
                print("  python scripts/test_ibkr.py")

    except ConnectionRefusedError:
        print("!! ConnectionRefused - Gateway / TWS 不在监听")
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
