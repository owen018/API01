"""fubon_client 邏輯測試（用假的 REST 回傳，不登入、不連線）.

執行：python tests/test_fubon_client_mock.py
"""
import sys
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from basis_engine import Product
from fubon_client import (
    MAX_PER_CONNECTION, FubonClient, _extract_subscribed_symbols, format_trade_time,
)


class FakeFutOpt:
    def __init__(self, products, tickers, quotes):
        self._products, self._tickers, self._quotes = products, tickers, quotes

    class _Intraday:
        def __init__(self, outer):
            self._o = outer

        def products(self, **kw):
            assert kw["contractType"] == "S" and kw["type"] == "FUTURE"
            return {"data": self._o._products}

        def tickers(self, **kw):
            return {"data": self._o._tickers}

        def quote(self, symbol):
            return self._o._quotes[symbol]

    @property
    def intraday(self):
        return self._Intraday(self)


class FakeStock:
    def __init__(self, snapshots):
        self._snapshots = snapshots

    class _Snapshot:
        def __init__(self, outer):
            self._o = outer

        def quotes(self, market):
            return {"data": self._o._snapshots.get(market, [])}

    @property
    def snapshot(self):
        return self._Snapshot(self)

    class _Intraday:
        def quote(self, symbol):
            raise RuntimeError("不應被呼叫到（快照已涵蓋）")

    @property
    def intraday(self):
        return self._Intraday()


def test_load_products_picks_nearest_settlement():
    today = date.today()
    s1 = (today + timedelta(days=30)).isoformat()
    s2 = (today + timedelta(days=60)).isoformat()
    s_old = (today - timedelta(days=5)).isoformat()
    client = FubonClient()
    client.sdk = SimpleNamespace(marketdata=SimpleNamespace(rest_client=SimpleNamespace(
        futopt=FakeFutOpt(
            products=[
                {"symbol": "CD", "underlyingSymbol": "2330", "contractSize": 2000,
                 "name": "台積電期貨", "underlyingType": "S", "expiryType": "S"},
                {"symbol": "QF", "underlyingSymbol": "2330", "contractSize": 100,
                 "name": "小型台積電期貨", "underlyingType": "S", "expiryType": "S"},
            ],
            tickers=[
                {"symbol": "CDJ6", "settlementDate": s2},
                {"symbol": "CDF6", "settlementDate": s1},
                {"symbol": "CDZ5", "settlementDate": s_old},  # 已到期，跳過
                {"symbol": "QFF6", "settlementDate": s1},
            ],
            quotes={}))))
    products, warnings = client.load_products()
    by_root = {p.product_symbol: p for p in products}
    assert by_root["CD"].contract_symbol == "CDF6"
    assert by_root["CD"].settlement_date.isoformat() == s1
    assert by_root["QF"].contract_symbol == "QFF6"
    assert by_root["QF"].contract_size == 100
    assert not warnings


def test_build_connections_chunks_200():
    client = FubonClient()
    products = [Product(product_symbol=f"P{i:03d}", underlying_symbol=f"{1000+i}",
                        contract_size=2000, contract_symbol=f"P{i:03d}F6")
                for i in range(450)]
    conns = client.build_connections(products)
    assert [c.requested for c in conns] == [200, 200, 50, 200, 200, 50]
    assert all(c.requested <= MAX_PER_CONNECTION for c in conns)
    assert conns[0].label == "現貨-1" and conns[3].label == "期貨-1"


def test_spot_snapshot_from_market_snapshot():
    client = FubonClient()
    client.sdk = SimpleNamespace(marketdata=SimpleNamespace(rest_client=SimpleNamespace(
        stock=FakeStock({"TSE": [{"symbol": "2330", "closePrice": 99.0,
                                  "lastPrice": 99.5, "tradeVolume": 12345,
                                  "lastUpdated": 1765500000000}],
                         "OTC": [], "ESB": [], "TIB": []}))))
    p = Product(product_symbol="CD", underlying_symbol="2330", contract_size=2000)
    ok, fail = client.load_spot_snapshot([p])
    assert (ok, fail) == (1, 0)
    assert p.spot.price == 99.5 and p.spot.source == "快照"
    assert p.spot.trade_time is not None


def test_time_and_subscribed_parsing():
    # 微秒 epoch -> 台北時間字串
    assert format_trade_time(1765500000000000) is not None
    assert format_trade_time(1765500000000) is not None  # 毫秒也接受
    assert format_trade_time(None) is None
    assert _extract_subscribed_symbols({"symbol": "2330"}) == ["2330"]
    assert _extract_subscribed_symbols([{"symbol": "2330"}, {"symbol": "2303"}]) == ["2330", "2303"]
    assert _extract_subscribed_symbols({"symbols": ["2330"]}) == ["2330"]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"PASS {name}")
    print("全部通過")
