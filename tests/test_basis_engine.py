"""basis_engine 單元測試（不用登入、不用 SDK 即可跑）.

執行：python tests/test_basis_engine.py
"""
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from basis_engine import Filters, Product, Quote, compute_row, hedge_position, rank_products


def make_product(fut=100.0, spot=99.0, size=2000, days=30, fut_vol=100):
    p = Product(product_symbol="CD", underlying_symbol="2330",
                underlying_name="台積電", contract_size=size,
                contract_symbol="CDF6",
                settlement_date=date.today() + timedelta(days=days),
                spot=Quote(price=spot, volume=10000, trade_time="13:00:00", source="快照"),
                future=Quote(price=fut, volume=fut_vol, trade_time="13:00:01", source="快照"))
    return p


def test_hedge_position():
    assert hedge_position(2000) == (2000, 1, 2)    # 1 口 + 2 張
    assert hedge_position(100) == (1000, 10, 1)    # 10 口 + 1 張
    assert hedge_position(10000) == (10000, 1, 10)  # 1 口 + 10 張
    assert hedge_position(500) == (1000, 2, 1)


def test_positive_spread_math():
    # 台積電：期貨 100、現貨 99，價差 1 元，2000 股，毛利 2000
    # 現貨金額 99*2000=198000，手續費 198000*0.001425=282.15
    # 期貨保證金 100*2000*1*0.135=27000，期貨手續費 50
    # 淨利 2000-282.15-50=1667.85；投入 198000+27000=225000
    # 年化 1667.85/225000*365/30 = 0.09019...
    f = Filters(max_capital=1_000_000, min_fut_volume=0, margin_ratio=0.135,
                spot_fee_rate=0.001425, fut_fee_per_contract=50.0)
    row = compute_row(make_product(), f)
    assert row is not None
    assert row.shares == 2000 and row.fut_contracts == 1 and row.spot_lots == 2
    assert row.gross_profit == 2000.0
    assert abs(row.spot_fee - 282.15) < 0.01
    assert row.fut_fee == 50.0
    assert abs(row.net_profit - 1667.85) < 0.01
    assert row.invested == 225000.0
    assert abs(row.annualized - 1667.85 / 225000 * 365 / 30) < 1e-9


def test_negative_spread_excluded():
    f = Filters()
    assert compute_row(make_product(fut=98.0, spot=99.0), f) is None


def test_net_loss_excluded():
    # 價差只有 0.05 元：毛利 100 元，成本 282+50，淨利為負
    f = Filters()
    assert compute_row(make_product(fut=99.05, spot=99.0), f) is None


def test_capital_cap_and_volume_filter():
    f = Filters(max_capital=100_000)  # 投入 225000 超過上限
    assert compute_row(make_product(), f) is None
    f = Filters(min_fut_volume=200)  # 期貨量只有 100 口
    assert compute_row(make_product(), f) is None


def test_expired_excluded():
    f = Filters()
    assert compute_row(make_product(days=0), f) is None
    assert compute_row(make_product(days=-1), f) is None


def test_rank_top10_sorted():
    f = Filters(max_capital=10_000_000)
    products = [make_product(fut=99 + i * 0.5, spot=99.0, days=30) for i in range(1, 13)]
    rows = rank_products(products, f, top_n=10)
    assert len(rows) == 10
    vals = [r.annualized for r in rows]
    assert vals == sorted(vals, reverse=True)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"PASS {name}")
    print("全部通過")
