"""正價差計算引擎（純邏輯，不依賴富邦 SDK，方便單元測試）.

策略方向：買現貨、賣期貨（期貨價 > 現貨價才有正價差可賺）。
到期時假設期貨收斂至現貨價，每股毛利 = 期貨價 - 現貨價。

成本與資金假設（程式內與介面都要如實標示）：
- 現貨手續費：只計「買進一次」，金額 = 現貨價 x 總股數 x 現貨手續費率。
  未計賣出時的手續費與證交稅（規格只給了一個現貨手續費率）。
- 期貨手續費：只計「開倉單邊一次」，金額 = 每口單邊手續費 x 口數。
  未計平倉手續費；期貨到期以現金結算，不需再平倉買回。
- 不計資金成本（利息）與股利。
- 投入資金 = 現貨買進金額 + 期貨保證金；
  期貨保證金 = 期貨價 x 契約乘數 x 口數 x 保證金比例。
- 年化報酬率 = 預估淨利 / 投入資金 x 365 / 距結算日天數（日曆天）。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from typing import Optional

SPOT_LOT_SHARES = 1000  # 現貨 1 張 = 1000 股（股票與 ETF 皆同）


@dataclass
class Quote:
    """一筆行情：價格、成交量、成交時間、來源."""
    price: Optional[float] = None
    volume: Optional[float] = None  # 現貨：股數；期貨：口數
    trade_time: Optional[str] = None  # 顯示用字串，例如 "13:30:05"
    source: str = ""  # "快照" 或 "即時"


@dataclass
class Product:
    """一個股票期貨商品（一個 product root）+ 最近月合約 + 對應現貨."""
    product_symbol: str          # 例如 CD（台積電期貨商品代號）
    underlying_symbol: str       # 例如 2330
    underlying_name: str = ""
    contract_size: int = 2000    # 契約乘數：每口代表幾股
    underlying_type: str = ""    # S 個股 / E ETF
    contract_symbol: str = ""    # 最近月合約，例如 CDF?（實際代碼由 tickers 回傳）
    settlement_date: Optional[date] = None  # 實際結算日（tickers 的 settlementDate）
    spot: Quote = field(default_factory=Quote)
    future: Quote = field(default_factory=Quote)

    @property
    def days_to_settlement(self) -> Optional[int]:
        if self.settlement_date is None:
            return None
        return (self.settlement_date - date.today()).days


@dataclass
class Filters:
    max_capital: float = 1_000_000      # 資金上限（元）
    min_fut_volume: float = 0           # 期貨最低成交量（口）
    margin_ratio: float = 0.135         # 保證金比例，例如 0.135 = 13.5%
    spot_fee_rate: float = 0.001425     # 現貨手續費率，例如 0.001425 = 0.1425%
    fut_fee_per_contract: float = 50.0  # 期貨單邊手續費（元/口）


@dataclass
class BasisRow:
    product: Product
    spread: float
    shares: int            # 避險總股數 = LCM(契約乘數, 1000)
    fut_contracts: int     # 期貨口數
    spot_lots: int         # 現貨張數
    spot_amount: float     # 現貨買進金額
    margin: float          # 期貨保證金
    invested: float        # 投入資金 = 現貨金額 + 保證金
    gross_profit: float    # 價差毛利
    spot_fee: float
    fut_fee: float
    total_cost: float
    net_profit: float
    days: int
    annualized: float      # 年化報酬率（小數，例如 0.12 = 12%）

    @property
    def annualized_pct(self) -> float:
        return self.annualized * 100


def hedge_position(contract_size: int) -> tuple[int, int, int]:
    """回傳 (總股數, 期貨口數, 現貨張數).

    以整口期貨與整張現貨的最小共同股數避險：
    總股數 = lcm(契約乘數, 1000)，期貨口數 = 總股數 / 契約乘數，
    現貨張數 = 總股數 / 1000。
    例如乘數 2000 -> 2000 股、1 口、2 張；乘數 100 -> 1000 股、10 口、1 張；
    乘數 10000 -> 10000 股、1 口、10 張。
    """
    if contract_size <= 0:
        raise ValueError("契約乘數必須 > 0")
    shares = math.lcm(contract_size, SPOT_LOT_SHARES)
    return shares, shares // contract_size, shares // SPOT_LOT_SHARES


def compute_row(product: Product, filters: Filters) -> Optional[BasisRow]:
    """算出一檔的正價差結果；不符合條件回傳 None（並說明原因在呼叫端統計）."""
    fut = product.future.price
    spot = product.spot.price
    if fut is None or spot is None or fut <= 0 or spot <= 0:
        return None
    spread = fut - spot
    if spread <= 0:
        return None  # 只算正價差
    if product.future.volume is not None and product.future.volume < filters.min_fut_volume:
        return None
    days = product.days_to_settlement
    if days is None or days <= 0:
        return None  # 已到期或結算日不明，無法年化

    shares, fut_contracts, spot_lots = hedge_position(product.contract_size)
    spot_amount = spot * shares
    margin = fut * product.contract_size * fut_contracts * filters.margin_ratio
    invested = spot_amount + margin
    if invested <= 0 or invested > filters.max_capital:
        return None

    gross = spread * shares
    spot_fee = spot_amount * filters.spot_fee_rate
    fut_fee = filters.fut_fee_per_contract * fut_contracts
    total_cost = spot_fee + fut_fee
    net = gross - total_cost
    if net <= 0:
        return None  # 扣成本後沒賺，不列入排行
    annualized = net / invested * 365 / days
    return BasisRow(
        product=product, spread=spread, shares=shares,
        fut_contracts=fut_contracts, spot_lots=spot_lots,
        spot_amount=spot_amount, margin=margin, invested=invested,
        gross_profit=gross, spot_fee=spot_fee, fut_fee=fut_fee,
        total_cost=total_cost, net_profit=net, days=days,
        annualized=annualized,
    )


def rank_products(products: list[Product], filters: Filters, top_n: int = 10) -> list[BasisRow]:
    """篩選後依年化報酬率由高到低，只取前 top_n 筆."""
    rows = [r for p in products if (r := compute_row(p, filters)) is not None]
    rows.sort(key=lambda r: r.annualized, reverse=True)
    return rows[:top_n]
