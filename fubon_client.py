"""富邦 Neo SDK 包裝：登入、商品清單、快照、WebSocket 分組訂閱.

只讀行情，不提供下單（本程式完全不呼叫任何下單 API）。

已查核的 SDK 用法（fubon-neo 2.5.0，內含 fugle-marketdata 2.x）：
- 登入：sdk.login(身分證字號, 密碼, 憑證路徑, 憑證密碼)
        或 sdk.apikey_login(身分證字號, API Key, 憑證路徑, 憑證密碼)
- 行情連線：sdk.init_realtime()（預設 Speed 模式，trades 頻道可用）
- 商品清單：rest.futopt.intraday.products(type='FUTURE', exchange='TAIFEX',
    session='REGULAR', contractType='S', status='N')
    -> data[].symbol（商品代號，如 CD）、underlyingSymbol（2330）、
       contractSize（契約乘數）、underlyingType（S 個股 / E ETF）
- 合約清單：rest.futopt.intraday.tickers(type='FUTURE', exchange='TAIFEX',
    session='REGULAR', contractType='S')
    -> data[].symbol（合約代號）、settlementDate（實際結算日）、endDate
- 現貨快照：rest.stock.snapshot.quotes(market='TSE'/'OTC'/'ESB'/'TIB')
    （每 5 秒更新一次的市場快照；缺漏者再以 intraday.quote 個別補）
- 期貨快照：rest.futopt.intraday.quote(symbol=合約代號)
    -> closePrice / lastTrade{price,time} / total.tradeVolume
- WebSocket：ws.stock / ws.futopt，subscribe({'channel':'trades','symbol':...})，
    on('message') 收到 JSON 字串，event='data' 時 data={symbol,price,volume,time}
    （time 為微秒 epoch），event='subscribed' 為訂閱確認。
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from basis_engine import Product, Quote

TAIPEI = ZoneInfo("Asia/Taipei")
MAX_PER_CONNECTION = 200  # 每條 WebSocket 連線最多訂閱 200 個商品


def _parse_date(s) -> Optional[date]:
    if not s:
        return None
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def format_trade_time(value) -> Optional[str]:
    """把 epoch 時間（微秒 / 毫秒 / 秒皆可）轉成台北時間 HH:MM:SS."""
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v > 1e15:      # 微秒
        v /= 1e6
    elif v > 1e12:    # 毫秒
        v /= 1e3
    try:
        return datetime.fromtimestamp(v, tz=TAIPEI).strftime("%H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return None


def _extract_subscribed_symbols(data) -> list[str]:
    """從 subscribed / subscriptions 回覆中取出已確認的代碼（格式可能為 dict 或 list）."""
    out: list[str] = []
    if isinstance(data, dict):
        if isinstance(data.get("symbol"), str):
            out.append(data["symbol"])
        for key in ("symbols", "subscriptions"):
            v = data.get(key)
            if isinstance(v, list):
                for item in v:
                    if isinstance(item, str):
                        out.append(item)
                    elif isinstance(item, dict) and isinstance(item.get("symbol"), str):
                        out.append(item["symbol"])
        if isinstance(data.get("data"), (dict, list)):
            out += _extract_subscribed_symbols(data["data"])
    elif isinstance(data, list):
        for item in data:
            out += _extract_subscribed_symbols(item)
    return out


@dataclass
class LoginInfo:
    mode: str = "apikey"  # 'apikey' 或 'password'
    personal_id: str = ""
    secret: str = ""      # API Key 或登入密碼（只放記憶體，絕不寫檔、不印 log）
    cert_path: str = ""
    cert_pass: str = ""   # 憑證密碼（只放記憶體）


@dataclass
class WSConnection:
    label: str
    kind: str  # 'stock' 或 'futopt'
    symbols: list[str]
    client: object = None
    status: str = "未連線"
    requested: int = 0
    confirmed: set = field(default_factory=set)
    confirmed_count: int = 0  # 伺服器回覆無法對應代碼時用的計數
    error: str = ""
    connected: bool = False


class FubonClient:
    def __init__(self):
        self.sdk = None
        self.logged_in = False
        self._ws_token: Optional[str] = None
        self._ws_base_url: Optional[str] = None
        self._ws_version = None
        self.connections: list[WSConnection] = []

    # ---------------- 登入 / 登出 ----------------
    def login(self, info: LoginInfo):
        from fubon_neo.sdk import FubonSDK

        sdk = FubonSDK()
        if info.mode == "apikey":
            result = sdk.apikey_login(info.personal_id, info.secret,
                                      info.cert_path, info.cert_pass or info.personal_id)
        else:
            result = sdk.login(info.personal_id, info.secret,
                               info.cert_path, info.cert_pass)
        ok = bool(getattr(result, "is_success", False))
        if not ok:
            msg = getattr(result, "message", None) or "登入失敗（請檢查帳號、密碼/API Key 與憑證）"
            try:
                sdk.shutdown()
            except Exception:
                pass
            raise RuntimeError(str(msg))
        sdk.init_realtime()  # 預設 Speed 模式
        self.sdk = sdk
        self.logged_in = True
        self._remember_ws_config(sdk)

    def _remember_ws_config(self, sdk):
        """記下建立額外 WebSocket 連線所需的 token / base_url（供第 2 條以上連線用）."""
        try:
            wrapper = sdk.marketdata.websocket_client
            factory = getattr(wrapper, "_client", None)
            opts = getattr(factory, "options", {}) or {}
            self._ws_token = opts.get("sdk_token")
            self._ws_base_url = opts.get("base_url")
            self._ws_version = opts.get("version")
        except Exception:
            self._ws_token = None
            self._ws_base_url = None

    def logout(self):
        if self.sdk is None:
            return
        try:
            self.sdk.logout()
        except Exception:
            pass
        try:
            self.sdk.shutdown()
        except Exception:
            pass
        self.sdk = None
        self.logged_in = False
        self.connections = []

    # ---------------- 商品與最近月合約 ----------------
    def load_products(self) -> tuple[list[Product], list[str]]:
        """回傳 (最近月商品清單, 警告訊息). 每個商品只取結算日最近的一口合約."""
        rest = self.sdk.marketdata.rest_client.futopt
        products_resp = rest.intraday.products(
            type="FUTURE", exchange="TAIFEX", session="REGULAR",
            contractType="S", status="N")
        tickers_resp = rest.intraday.tickers(
            type="FUTURE", exchange="TAIFEX", session="REGULAR",
            contractType="S")
        warnings: list[str] = []
        products: list[Product] = []
        for item in products_resp.get("data", []):
            root = (item.get("symbol") or "").strip()
            underlying = (item.get("underlyingSymbol") or "").strip()
            try:
                size = int(item.get("contractSize") or 0)
            except (TypeError, ValueError):
                size = 0
            if not root or not underlying or size <= 0:
                continue
            if item.get("expiryType") not in (None, "", "S"):
                continue  # 只要標準月合約，不要週合約
            products.append(Product(
                product_symbol=root, underlying_symbol=underlying,
                underlying_name=item.get("name") or "",
                contract_size=size,
                underlying_type=item.get("underlyingType") or "",
            ))
        if not products:
            raise RuntimeError("商品清單為空：請確認帳號有期貨行情權限")

        # 合約代號以商品代號開頭（例如 CD -> CDF?），取結算日最近者
        roots = sorted({p.product_symbol for p in products}, key=len, reverse=True)
        tickers_by_root: dict[str, list[dict]] = {r: [] for r in roots}
        for t in tickers_resp.get("data", []):
            sym = (t.get("symbol") or "").strip()
            if not sym or t.get("isSpread"):
                continue
            for r in roots:
                if sym.startswith(r):
                    tickers_by_root[r].append(t)
                    break
        today = date.today()
        kept: list[Product] = []
        for p in products:
            cands = []
            for t in tickers_by_root.get(p.product_symbol, []):
                settle = _parse_date(t.get("settlementDate")) or _parse_date(t.get("endDate"))
                if settle is None or settle <= today:
                    continue
                cands.append((settle, _parse_date(t.get("endDate")) or settle,
                              (t.get("symbol") or "").strip()))
            if not cands:
                warnings.append(f"{p.product_symbol}（{p.underlying_symbol}）：無未到期合約，已跳過")
                continue
            cands.sort()
            settle, _, sym = cands[0]
            p.contract_symbol = sym
            p.settlement_date = settle
            kept.append(p)
        return kept, warnings

    # ---------------- 快照 ----------------
    def load_spot_snapshot(self, products: list[Product]) -> tuple[int, int]:
        """現貨快照：先用市場快照（TSE/OTC/ESB/TIB）一次取回，缺漏再個別補 quote.
        回傳 (成功筆數, 失敗筆數)."""
        rest = self.sdk.marketdata.rest_client.stock
        by_symbol: dict[str, dict] = {}
        for market in ("TSE", "OTC", "ESB", "TIB"):
            try:
                resp = rest.snapshot.quotes(market=market)
            except Exception:
                continue
            for row in resp.get("data", []):
                sym = (row.get("symbol") or "").strip()
                if sym:
                    by_symbol[sym] = row
        ok = fail = 0
        missing: list[Product] = []
        for p in products:
            row = by_symbol.get(p.underlying_symbol)
            if row is None:
                missing.append(p)
                continue
            price = row.get("lastPrice") or row.get("closePrice")
            if price is None:
                missing.append(p)
                continue
            p.spot = Quote(price=float(price),
                           volume=row.get("tradeVolume"),
                           trade_time=format_trade_time(row.get("lastUpdated")),
                           source="快照")
            ok += 1
        # 缺漏者個別補 quote（數量通常很少）
        for p in missing:
            try:
                q = rest.intraday.quote(symbol=p.underlying_symbol)
                price = (q.get("lastTrade") or {}).get("price") or q.get("closePrice")
                if price is None:
                    raise RuntimeError("無成交價")
                lt = q.get("lastTrade") or {}
                p.spot = Quote(price=float(price),
                               volume=(q.get("total") or {}).get("tradeVolume"),
                               trade_time=format_trade_time(lt.get("time") or q.get("closeTime")),
                               source="快照")
                ok += 1
            except Exception:
                fail += 1
        return ok, fail

    def load_futures_snapshot(self, products: list[Product], batch_size: int = 20,
                              interval_s: float = 1.0, progress_cb: Callable = None,
                              stop_event: threading.Event = None) -> tuple[int, int]:
        """期貨快照：依速率限制分批讀取，每批之間暫停 interval_s 秒。
        429 時多等 5 秒重試一次。回傳 (成功筆數, 失敗筆數)."""
        rest = self.sdk.marketdata.rest_client.futopt
        total = len(products)
        ok = fail = 0
        for start in range(0, total, max(1, batch_size)):
            if stop_event is not None and stop_event.is_set():
                break
            batch = products[start:start + batch_size]
            for p in batch:
                if stop_event is not None and stop_event.is_set():
                    break
                try:
                    q = self._futures_quote_with_retry(rest, p.contract_symbol)
                    price = (q.get("lastTrade") or {}).get("price") or q.get("closePrice")
                    if price is None:
                        raise RuntimeError("無成交價")
                    lt = q.get("lastTrade") or {}
                    source = "快照·試撮" if q.get("isTrial") else "快照"
                    p.future = Quote(price=float(price),
                                     volume=(q.get("total") or {}).get("tradeVolume"),
                                     trade_time=format_trade_time(lt.get("time") or q.get("closeTime")),
                                     source=source)
                    ok += 1
                except Exception:
                    fail += 1
                if progress_cb:
                    progress_cb(ok + fail, total, fail)
            if start + batch_size < total and interval_s > 0:
                time.sleep(interval_s)
        return ok, fail

    @staticmethod
    def _futures_quote_with_retry(rest, symbol: str):
        try:
            return rest.intraday.quote(symbol=symbol)
        except Exception as e:
            if "429" in str(e) or "Rate limit" in str(e):
                time.sleep(5)
                return rest.intraday.quote(symbol=symbol)
            raise

    # ---------------- WebSocket ----------------
    def build_connections(self, products: list[Product]) -> list[WSConnection]:
        """現貨與期貨各自分組，每條連線最多 200 個商品."""
        self.connections = []
        spot_syms = sorted({p.underlying_symbol for p in products})
        fut_syms = sorted({p.contract_symbol for p in products if p.contract_symbol})
        for kind, syms in (("stock", spot_syms), ("futopt", fut_syms)):
            for i in range(0, len(syms), MAX_PER_CONNECTION):
                chunk = syms[i:i + MAX_PER_CONNECTION]
                n = i // MAX_PER_CONNECTION + 1
                self.connections.append(WSConnection(
                    label=f"{'現貨' if kind == 'stock' else '期貨'}-{n}",
                    kind=kind, symbols=chunk, requested=len(chunk)))
        return self.connections

    def _extra_ws_client(self, kind: str):
        """建立第 2 條以上的 WebSocket 連線（與 SDK 同一組 token / base_url）."""
        from fugle_marketdata import HealthCheckConfig, WebSocketClient

        if not self._ws_token or not self._ws_base_url:
            raise RuntimeError("無法取得行情 token，建立額外連線失敗")
        factory = WebSocketClient(
            sdk_token=self._ws_token, base_url=self._ws_base_url,
            health_check=HealthCheckConfig(enabled=True, ping_interval=30000,
                                           max_missed_pongs=2))
        if self._ws_version:
            # 只有明確指定版本時才帶入，避免版本參數造成連線失敗
            pass
        return getattr(factory, kind)

    def connect_all(self, on_trade: Callable, on_status: Callable = None):
        """連線並訂閱全部連線（每條連線在自己的執行緒連線，避免互相卡住）."""
        ws = self.sdk.marketdata.websocket_client
        threads: list[threading.Thread] = []
        for idx, conn in enumerate(self.connections):
            if idx == 0 and conn.kind == "stock":
                client = ws.stock
            elif conn.kind == "futopt" and not any(
                    c.kind == "futopt" and c.client is not None for c in self.connections[:idx]):
                client = ws.futopt
            else:
                try:
                    client = self._extra_ws_client(conn.kind)
                except Exception as e:
                    conn.status = "連線失敗"
                    conn.error = str(e)
                    if on_status:
                        on_status(conn)
                    continue
            conn.client = client
            t = threading.Thread(target=self._connect_one,
                                 args=(conn, on_trade, on_status), daemon=True)
            t.start()
            threads.append(t)
        return threads

    def _connect_one(self, conn: WSConnection, on_trade, on_status):
        client = conn.client
        try:
            client.on("message", lambda msg: self._handle_message(conn, msg, on_trade, on_status))
            client.on("error", lambda err: self._handle_error(conn, err, on_status))
            conn.status = "連線中"
            if on_status:
                on_status(conn)
            client.connect()  # 會等到認證完成才回傳；失敗會 raise
            conn.connected = True
            conn.status = "已連線"
            if on_status:
                on_status(conn)
            for sym in conn.symbols:
                try:
                    client.subscribe({"channel": "trades", "symbol": sym})
                except Exception as e:
                    conn.error = f"訂閱 {sym} 失敗：{e}"
                    if on_status:
                        on_status(conn)
                time.sleep(0.01)
            try:
                client.subscriptions()
            except Exception:
                pass
        except Exception as e:
            conn.status = "連線失敗"
            conn.error = str(e)
            if on_status:
                on_status(conn)

    def _handle_error(self, conn: WSConnection, err, on_status):
        conn.error = str(err)
        conn.status = "連線錯誤"
        if on_status:
            on_status(conn)

    def _handle_message(self, conn: WSConnection, msg, on_trade, on_status):
        try:
            data = json.loads(msg) if isinstance(msg, str) else msg
        except Exception:
            return
        if not isinstance(data, dict):
            return
        event = data.get("event")
        if event == "data" and data.get("channel") == "trades":
            d = data.get("data") or {}
            sym = d.get("symbol")
            price = d.get("price")
            if sym is None or price is None:
                return
            conn.confirmed.add(str(sym))
            on_trade(conn.kind, str(sym), float(price), d.get("volume"),
                     format_trade_time(d.get("time")), bool(d.get("isTrial")))
        elif event in ("subscribed", "subscriptions"):
            syms = _extract_subscribed_symbols(data.get("data"))
            if syms:
                conn.confirmed.update(syms)
            else:
                conn.confirmed_count += 1
            if on_status:
                on_status(conn)
        elif event == "error":
            conn.error = str((data.get("data") or {}).get("message") or data)
            conn.status = "訂閱錯誤"
            if on_status:
                on_status(conn)

    def unsubscribe_all(self):
        """取消本程式全部訂閱並關閉 WebSocket（重新登入 / 登出前呼叫）."""
        for conn in self.connections:
            client = conn.client
            if client is None:
                continue
            for sym in conn.symbols:
                try:
                    client.unsubscribe({"channel": "trades", "symbol": sym})
                except Exception:
                    pass
            try:
                client.disconnect()
            except Exception:
                pass
            conn.client = None
            conn.connected = False
            conn.status = "已關閉"
        self.connections = []
