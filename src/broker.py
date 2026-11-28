"""IBKR Broker 封装 - 用 ib_insync 连 TWS / Gateway。

三道安全开关（任一不满足强制走 paper）：
  1. config.yaml: broker.mode = "live"
  2. config.yaml: broker.i_understand_real_money = true
  3. shell env: IBKR_LIVE_CONFIRM=YES

端口：
  IB Gateway paper: 4002    IB Gateway live: 4001
  TWS paper:        7497    TWS live:        7496
"""
from __future__ import annotations

import logging
import os

from ib_insync import IB, Stock, LimitOrder

log = logging.getLogger(__name__)

PORTS = {
    ("gateway", "paper"): 4002,
    ("gateway", "live"):  4001,
    ("tws", "paper"):     7497,
    ("tws", "live"):      7496,
}


class Broker:
    def __init__(
        self,
        mode: str = "paper",
        client: str = "gateway",
        host: str = "127.0.0.1",
        client_id: int = 1,
        i_understand: bool = False,
    ):
        self.client = client
        self.host = host
        self.client_id = client_id
        self.requested_mode = mode

        # 三道安全开关
        live_confirm = os.environ.get("IBKR_LIVE_CONFIRM") == "YES"
        if mode == "live" and not (i_understand and live_confirm):
            log.warning(
                "Live mode requested but switches incomplete "
                "(i_understand=%s, IBKR_LIVE_CONFIRM=%s) -> forcing PAPER",
                i_understand, live_confirm,
            )
            mode = "paper"
        self.mode = mode
        self.ib = IB()

    @property
    def port(self) -> int:
        return PORTS[(self.client, self.mode)]

    @property
    def is_live(self) -> bool:
        return self.mode == "live"

    def connect(self):
        self.ib.connect(self.host, self.port, clientId=self.client_id, timeout=15)
        log.info("Connected: %s @ %s:%d (clientId=%d)", self.mode.upper(), self.host, self.port, self.client_id)
        return self

    def disconnect(self):
        if self.ib.isConnected():
            self.ib.disconnect()

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *args):
        self.disconnect()

    # ---------- 查询 ----------
    def get_account_summary(self) -> dict:
        keep = {
            "NetLiquidation",
            "BuyingPower",
            "TotalCashValue",
            "GrossPositionValue",
            "AvailableFunds",
            "MaintMarginReq",
        }
        vals = self.ib.accountSummary()
        return {v.tag: v.value for v in vals if v.tag in keep}

    def get_positions(self) -> list[dict]:
        return [
            {
                "symbol": p.contract.symbol,
                "qty": float(p.position),
                "avg_cost": float(p.avgCost),
                "exchange": p.contract.exchange,
            }
            for p in self.ib.positions()
        ]

    def get_open_orders(self) -> list[dict]:
        return [
            {
                "order_id": t.order.orderId,
                "symbol": t.contract.symbol,
                "action": t.order.action,
                "qty": float(t.order.totalQuantity),
                "price": float(t.order.lmtPrice or 0),
                "status": t.orderStatus.status,
                "tif": t.order.tif,
            }
            for t in self.ib.openTrades()
        ]

    # ---------- 下单 ----------
    def place_limit_order(
        self,
        symbol: str,
        action: str,
        qty: int,
        limit_price: float,
        tif: str = "GTC",
        dry_run: bool = True,
    ) -> dict:
        contract = Stock(symbol, "SMART", "USD")
        self.ib.qualifyContracts(contract)

        order = LimitOrder(action, qty, limit_price)
        order.tif = tif

        prefix = "DRY-RUN" if dry_run else self.mode.upper()
        log.info(
            "[%s] %s %s %d @ $%.2f (%s)",
            prefix, action, symbol, qty, limit_price, tif,
        )

        if dry_run:
            return {
                "status": "dry-run",
                "symbol": symbol, "action": action,
                "qty": qty, "price": limit_price, "tif": tif,
            }

        trade = self.ib.placeOrder(contract, order)
        self.ib.sleep(1)
        return {
            "status": trade.orderStatus.status or "submitted",
            "order_id": trade.order.orderId,
            "symbol": symbol, "action": action,
            "qty": qty, "price": limit_price, "tif": tif,
        }

    def cancel_all_open_orders(self, dry_run: bool = True) -> int:
        n = 0
        for trade in self.ib.openTrades():
            if dry_run:
                log.info("[DRY-RUN] cancel order %d", trade.order.orderId)
            else:
                self.ib.cancelOrder(trade.order)
            n += 1
        return n
