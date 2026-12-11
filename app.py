"""個股期貨正價差監控 — Windows 桌面程式（Tkinter，std lib，不用網頁）.

執行方式（Windows）：
    python -m venv venv
    venv\\Scripts\\activate
    pip install -r requirements.txt
    python app.py
或直接雙擊 run.bat。

流程：開啟程式「不會」自動登入 -> 按「登入」才連線 -> 登入後自動載入
商品、讀一次快照、再以 WebSocket 更新 -> 排行只顯示正價差前 10 名。
「重新登入」會先取消本程式訂閱、關閉 WebSocket 並登出，再重新登入。
本程式只讀行情，不提供下單功能。
"""
from __future__ import annotations

import json
import math
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from pathlib import Path

from basis_engine import Filters, Product, rank_products
from fubon_client import FubonClient, LoginInfo

APP_DIR = Path(__file__).resolve().parent
SETTINGS_FILE = APP_DIR / "settings.json"

DEFAULTS = {
    "personal_id": "",
    "cert_path": "",
    "login_mode": "apikey",
    "max_capital": 1_000_000,
    "min_fut_volume": 0,
    "margin_ratio_pct": 13.5,
    "spot_fee_rate_pct": 0.1425,
    "fut_fee_per_contract": 50.0,
    "batch_size": 20,
    "batch_interval_s": 1.0,
}

ASSUMPTIONS = (
    "估算假設：成本只計現貨買進手續費一次＋期貨開倉單邊手續費一次，"
    "未計平倉、證交稅、資金成本與股利；投入資金＝現貨買進金額＋期貨保證金；"
    "年化＝淨利／投入資金×365／距結算日天數。排行僅供參考，非投資建議。"
)


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("個股期貨正價差監控")
        self.geometry("1120x780")
        self.minsize(1000, 680)

        self.client = FubonClient()
        self.products: list[Product] = []
        self.rows = []
        self.q: queue.Queue = queue.Queue()
        self.busy = False
        self.dirty = False
        self.stop_event = threading.Event()
        self.batch_n, self.batch_interval = 20, 1.0
        self.selected_contract: str | None = None
        self.conn_status: dict[str, str] = {}
        self.settings = self._load_settings()

        self._build_style()
        self._build_ui()
        self._fill_settings()
        self._set_status("未登入", "尚未登入。請填好登入資料後按「登入」。")
        self.after(200, self._poll_queue)

    # ---------- 設定檔（只存非機密欄位） ----------
    def _load_settings(self) -> dict:
        try:
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            return {**DEFAULTS, **{k: v for k, v in data.items() if k in DEFAULTS}}
        except Exception:
            return dict(DEFAULTS)

    def _save_settings(self):
        try:
            SETTINGS_FILE.write_text(
                json.dumps(self.settings, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:
            self._log(f"設定儲存失敗：{e}")

    # ---------- UI ----------
    def _build_style(self):
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TLabel", font=("Microsoft JhengHei", 10))
        style.configure("TButton", font=("Microsoft JhengHei", 10), padding=6)
        style.configure("Accent.TButton", foreground="white", background="#0b5fa5")
        style.configure("TLabelframe.Label", font=("Microsoft JhengHei", 10, "bold"))
        style.configure("Treeview", font=("Microsoft JhengHei", 10), rowheight=26)
        style.configure("Treeview.Heading", font=("Microsoft JhengHei", 10, "bold"))

    def _build_ui(self):
        top = ttk.Frame(self, padding=(12, 8, 12, 4))
        top.pack(fill="x")
        ttk.Label(top, text="個股期貨正價差監控",
                  font=("Microsoft JhengHei", 15, "bold")).pack(side="left")
        self.status_var = tk.StringVar(value="未登入")
        ttk.Label(top, textvariable=self.status_var,
                  font=("Microsoft JhengHei", 10, "bold"), foreground="#0b5fa5").pack(side="right")

        # ---- 登入 ----
        login = ttk.LabelFrame(self, text="登入（開啟程式不會自動登入）", padding=10)
        login.pack(fill="x", padx=12, pady=4)
        self.login_mode = tk.StringVar(value="apikey")
        ttk.Radiobutton(login, text="API Key 登入", variable=self.login_mode,
                        value="apikey").grid(row=0, column=0, sticky="w")
        ttk.Radiobutton(login, text="帳號密碼登入", variable=self.login_mode,
                        value="password").grid(row=0, column=1, sticky="w")
        ttk.Label(login, text="身分證字號 / 登入 ID").grid(row=1, column=0, sticky="w", pady=2)
        self.id_entry = ttk.Entry(login, width=22)
        self.id_entry.grid(row=1, column=1, sticky="w", pady=2)
        ttk.Label(login, text="API Key / 密碼").grid(row=1, column=2, sticky="w", padx=(12, 0))
        self.secret_entry = ttk.Entry(login, width=28, show="*")
        self.secret_entry.grid(row=1, column=3, sticky="w", pady=2)
        ttk.Label(login, text="憑證路徑").grid(row=2, column=0, sticky="w", pady=2)
        self.cert_entry = ttk.Entry(login, width=52)
        self.cert_entry.grid(row=2, column=1, columnspan=2, sticky="w", pady=2)
        ttk.Button(login, text="瀏覽…", command=self._browse_cert).grid(row=2, column=3, sticky="w")
        ttk.Label(login, text="憑證密碼").grid(row=3, column=0, sticky="w", pady=2)
        self.cert_pass_entry = ttk.Entry(login, width=22, show="*")
        self.cert_pass_entry.grid(row=3, column=1, sticky="w", pady=2)
        ttk.Label(login, text="密碼與憑證密碼只放記憶體，不寫檔、不印 log。",
                  foreground="#666666").grid(row=3, column=2, columnspan=2, sticky="w")
        btns = ttk.Frame(login)
        btns.grid(row=4, column=0, columnspan=4, sticky="w", pady=(6, 0))
        self.login_btn = ttk.Button(btns, text="登入", command=self.on_login, style="Accent.TButton")
        self.login_btn.pack(side="left", padx=(0, 8))
        self.relogin_btn = ttk.Button(btns, text="重新登入", command=self.on_relogin)
        self.relogin_btn.pack(side="left", padx=(0, 8))
        self.logout_btn = ttk.Button(btns, text="登出", command=self.on_logout)
        self.logout_btn.pack(side="left")

        # ---- 篩選 ----
        filt = ttk.LabelFrame(self, text="篩選條件", padding=10)
        filt.pack(fill="x", padx=12, pady=4)
        self.filter_entries: dict[str, ttk.Entry] = {}
        specs = [
            ("max_capital", "資金上限（元）"), ("min_fut_volume", "期貨最低成交量（口）"),
            ("margin_ratio_pct", "保證金比例（%）"), ("spot_fee_rate_pct", "現貨手續費率（%）"),
            ("fut_fee_per_contract", "期貨單邊手續費（元/口）"),
            ("batch_size", "快照每批筆數"), ("batch_interval_s", "每批間隔（秒）"),
        ]
        for i, (key, label) in enumerate(specs):
            r, c = divmod(i, 4)
            ttk.Label(filt, text=label).grid(row=r, column=c * 2, sticky="w", padx=(0, 4), pady=2)
            e = ttk.Entry(filt, width=12)
            e.grid(row=r, column=c * 2 + 1, sticky="w", padx=(0, 16), pady=2)
            self.filter_entries[key] = e
        ttk.Button(filt, text="套用篩選", command=self.on_apply_filters).grid(
            row=0, column=8, rowspan=2, padx=(8, 0))
        ttk.Button(filt, text="重新整理商品與快照", command=self.on_refresh).grid(
            row=0, column=9, rowspan=2, padx=(8, 0))

        # ---- 進度與連線 ----
        prog = ttk.Frame(self, padding=(12, 2, 12, 2))
        prog.pack(fill="x")
        self.progress_var = tk.StringVar(value="")
        ttk.Label(prog, textvariable=self.progress_var).pack(side="left")
        self.progress = ttk.Progressbar(prog, length=260, mode="determinate")
        self.progress.pack(side="left", padx=8)
        self.conn_var = tk.StringVar(value="連線：尚未建立")
        ttk.Label(prog, textvariable=self.conn_var).pack(side="left", padx=8)

        # ---- 排行 ----
        rank = ttk.LabelFrame(self, text="正價差排行（年化報酬率前 10 名，點選看明細）", padding=8)
        rank.pack(fill="both", expand=True, padx=12, pady=4)
        cols = ("rank", "underlying", "product", "contract", "settle", "days",
                "spot", "fut", "spread", "annual", "net", "invested")
        self.tree = ttk.Treeview(rank, columns=cols, show="headings", selectmode="browse")
        headers = {
            "rank": "排名", "underlying": "標的", "product": "期貨商品",
            "contract": "合約", "settle": "結算日", "days": "距結算日",
            "spot": "現貨價", "fut": "期貨價", "spread": "價差",
            "annual": "年化報酬率", "net": "預估淨利", "invested": "投入資金",
        }
        widths = {"rank": 50, "underlying": 90, "product": 80, "contract": 80,
                  "settle": 100, "days": 80, "spot": 80, "fut": 80, "spread": 70,
                  "annual": 110, "net": 110, "invested": 110}
        for col in cols:
            self.tree.heading(col, text=headers[col])
            self.tree.column(col, width=widths[col], anchor="center")
        self.tree.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(rank, orient="vertical", command=self.tree.yview)
        sb.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.bind("<<TreeviewSelect>>", self.on_select_row)

        # ---- 明細 ----
        detail = ttk.LabelFrame(self, text="明細", padding=8)
        detail.pack(fill="x", padx=12, pady=4)
        self.detail_text = tk.Text(detail, height=5, font=("Microsoft JhengHei", 10),
                                   state="disabled", wrap="word")
        self.detail_text.pack(fill="x")

        # ---- log ----
        logf = ttk.LabelFrame(self, text="訊息 / 錯誤", padding=8)
        logf.pack(fill="x", padx=12, pady=4)
        self.log_text = tk.Text(logf, height=4, font=("Microsoft JhengHei", 9),
                                state="disabled", wrap="word", foreground="#333333")
        self.log_text.pack(fill="x")

        ttk.Label(self, text=ASSUMPTIONS, wraplength=1080, justify="left",
                  font=("Microsoft JhengHei", 9), foreground="#666666").pack(
                      fill="x", padx=12, pady=(0, 8))

    def _fill_settings(self):
        s = self.settings
        self.login_mode.set(s["login_mode"])
        self.id_entry.insert(0, s["personal_id"])
        self.cert_entry.insert(0, s["cert_path"])
        for key, entry in self.filter_entries.items():
            entry.insert(0, str(s[key]))

    # ---------- 小工具 ----------
    def _log(self, msg: str):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", msg + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _set_status(self, status: str, progress: str = ""):
        self.status_var.set(status)
        if progress:
            self.progress_var.set(progress)

    def _read_filters(self) -> Filters:
        def f(key, default):
            try:
                return float(self.filter_entries[key].get())
            except ValueError:
                return default
        return Filters(
            max_capital=f("max_capital", DEFAULTS["max_capital"]),
            min_fut_volume=f("min_fut_volume", 0),
            margin_ratio=f("margin_ratio_pct", 13.5) / 100,
            spot_fee_rate=f("spot_fee_rate_pct", 0.1425) / 100,
            fut_fee_per_contract=f("fut_fee_per_contract", 50.0),
        )

    def _batch_settings(self) -> tuple[int, float]:
        try:
            n = max(1, int(float(self.filter_entries["batch_size"].get())))
        except ValueError:
            n = 20
        try:
            sec = max(0.0, float(self.filter_entries["batch_interval_s"].get()))
        except ValueError:
            sec = 1.0
        return n, sec

    def _save_current_settings(self):
        self.settings.update({
            "personal_id": self.id_entry.get().strip(),
            "cert_path": self.cert_entry.get().strip(),
            "login_mode": self.login_mode.get(),
            "max_capital": self.filter_entries["max_capital"].get(),
            "min_fut_volume": self.filter_entries["min_fut_volume"].get(),
            "margin_ratio_pct": self.filter_entries["margin_ratio_pct"].get(),
            "spot_fee_rate_pct": self.filter_entries["spot_fee_rate_pct"].get(),
            "fut_fee_per_contract": self.filter_entries["fut_fee_per_contract"].get(),
            "batch_size": self.filter_entries["batch_size"].get(),
            "batch_interval_s": self.filter_entries["batch_interval_s"].get(),
        })
        # 數值欄位盡量存成數字，失敗就留字串，下次讀取時再轉
        for k in ("max_capital", "min_fut_volume", "margin_ratio_pct",
                  "spot_fee_rate_pct", "fut_fee_per_contract",
                  "batch_size", "batch_interval_s"):
            try:
                self.settings[k] = float(self.settings[k])
            except (TypeError, ValueError):
                pass
        self._save_settings()

    def _browse_cert(self):
        path = filedialog.askopenfilename(title="選擇憑證檔案")
        if path:
            self.cert_entry.delete(0, "end")
            self.cert_entry.insert(0, path)

    def _set_busy(self, busy: bool):
        self.busy = busy
        state = "disabled" if busy else "normal"
        for b in (self.login_btn, self.relogin_btn, self.logout_btn):
            b.configure(state=state)

    # ---------- 背景工作 ----------
    def _run_in_thread(self, fn):
        threading.Thread(target=fn, daemon=True).start()

    def _login_info(self) -> LoginInfo | None:
        pid = self.id_entry.get().strip()
        secret = self.secret_entry.get()
        cert = self.cert_entry.get().strip()
        if not pid or not secret or not cert:
            messagebox.showwarning("登入資料不完整", "請填寫身分證字號、API Key/密碼與憑證路徑。")
            return None
        return LoginInfo(mode=self.login_mode.get(), personal_id=pid,
                         secret=secret, cert_path=cert,
                         cert_pass=self.cert_pass_entry.get())

    def on_login(self):
        info = self._login_info()
        if info is None or self.busy:
            return
        self._save_current_settings()
        self.batch_n, self.batch_interval = self._batch_settings()
        self._set_busy(True)
        self._set_status("登入中", "登入中…")
        self._run_in_thread(lambda: self._worker_login_and_load(info))

    def on_relogin(self):
        info = self._login_info()
        if info is None or self.busy:
            return
        self._save_current_settings()
        self.batch_n, self.batch_interval = self._batch_settings()
        self._set_busy(True)
        self._set_status("重新登入中", "先取消訂閱、關閉 WebSocket 並登出，再重新登入…")
        self._run_in_thread(lambda: self._worker_relogin(info))

    def on_logout(self):
        if self.busy:
            return
        self._set_busy(True)
        self._run_in_thread(self._worker_logout)

    def on_refresh(self):
        if self.busy or not self.client.logged_in:
            if not self.client.logged_in:
                messagebox.showinfo("尚未登入", "請先登入。")
            return
        self.batch_n, self.batch_interval = self._batch_settings()
        self._set_busy(True)
        self._set_status("重新整理中", "取消訂閱後重新載入商品與快照…")
        self._run_in_thread(self._worker_refresh)

    def on_apply_filters(self):
        self._save_current_settings()
        self._recompute()
        self._log("已套用篩選條件，排行已更新。")

    def _worker_login_and_load(self, info: LoginInfo):
        try:
            self.client.login(info)
            self.q.put(("step", ("已登入", "登入成功，載入商品清單…")))
            self._worker_load_all()
        except Exception as e:
            self.q.put(("error", f"登入失敗：{e}"))
        finally:
            self.q.put(("idle", None))

    def _worker_relogin(self, info: LoginInfo):
        try:
            self.stop_event.set()
            self.client.unsubscribe_all()
            self.client.logout()
            self.q.put(("step", ("已登出", "已登出，重新登入中…")))
            self.products = []
            self.rows = []
            self.q.put(("refresh", None))
            self.stop_event.clear()
            self.client.login(info)
            self.q.put(("step", ("已登入", "重新登入成功，載入商品清單…")))
            self._worker_load_all()
        except Exception as e:
            self.q.put(("error", f"重新登入失敗：{e}"))
        finally:
            self.q.put(("idle", None))

    def _worker_logout(self):
        try:
            self.stop_event.set()
            self.client.unsubscribe_all()
            self.client.logout()
            self.products = []
            self.rows = []
            self.q.put(("refresh", None))
            self.q.put(("step", ("未登入", "已登出。")))
            self.q.put(("conn", "連線：尚未建立"))
            self.q.put(("clear_secret", None))
        except Exception as e:
            self.q.put(("error", f"登出時發生錯誤：{e}"))
        finally:
            self.q.put(("idle", None))

    def _worker_refresh(self):
        try:
            self.stop_event.set()
            self.client.unsubscribe_all()
            self.stop_event.clear()
            self._worker_load_all()
        except Exception as e:
            self.q.put(("error", f"重新整理失敗：{e}"))
        finally:
            self.q.put(("idle", None))

    def _worker_load_all(self):
        """登入後：商品 -> 現貨快照 -> 期貨快照（分批）-> WebSocket 訂閱."""
        products, warnings = self.client.load_products()
        self.products = products
        for w in warnings:
            self.q.put(("log", w))
        self.q.put(("step", ("已連線", f"商品 {len(products)} 檔，讀取現貨快照…")))
        ok, fail = self.client.load_spot_snapshot(products)
        self.q.put(("log", f"現貨快照：成功 {ok} 筆，失敗 {fail} 筆"))
        self.q.put(("step", ("已連線", "讀取期貨快照（分批）…")))
        batch_n, interval = self.batch_n, self.batch_interval
        self.q.put(("progress_max", len(products)))
        ok, fail = self.client.load_futures_snapshot(
            products, batch_size=batch_n, interval_s=interval,
            progress_cb=lambda d, t, f: self.q.put(("progress", (d, t, f))),
            stop_event=self.stop_event)
        self.q.put(("log", f"期貨快照：成功 {ok} 筆，失敗 {fail} 筆"))
        self.q.put(("progress", (len(products), len(products), fail)))
        self.dirty = True
        self.q.put(("step", ("已連線", "建立 WebSocket 訂閱…")))
        self.client.build_connections(products)
        self.client.connect_all(self._on_trade, self._on_conn_status)
        self.q.put(("step", ("監控中", f"監控中：{len(products)} 檔商品，WebSocket 更新即時行情。")))

    # ---------- WebSocket 回呼（背景執行緒，只放 queue） ----------
    def _on_trade(self, kind, symbol, price, volume, trade_time, is_trial):
        if is_trial:
            return  # 試撮價不是真實成交，不更新
        self.q.put(("trade", (kind, symbol, price, volume, trade_time)))

    def _on_conn_status(self, conn):
        confirmed = len(conn.confirmed) + conn.confirmed_count
        self.q.put(("conn_status", (conn.label, conn.status, conn.requested,
                                    confirmed, conn.error)))

    # ---------- 主執行緒：處理 queue ----------
    def _poll_queue(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "trade":
                    self._apply_trade(*payload)
                elif kind == "step":
                    self._set_status(payload[0], payload[1])
                elif kind == "log":
                    self._log(payload)
                elif kind == "error":
                    self._log(payload)
                    self._set_status("發生錯誤", payload)
                    messagebox.showerror("錯誤", payload)
                elif kind == "progress":
                    done, total, fail = payload
                    self.progress["maximum"] = total
                    self.progress["value"] = done
                    self.progress_var.set(f"期貨快照 {done}/{total}，失敗 {fail} 筆")
                elif kind == "progress_max":
                    self.progress["maximum"] = payload
                    self.progress["value"] = 0
                elif kind == "conn_status":
                    label, status, req, conf, err = payload
                    self.conn_status[label] = (
                        f"{label}：{status} {conf}/{req}"
                        + (f"（{err}）" if err else ""))
                    self.conn_var.set("｜".join(self.conn_status.values()))
                    if err:
                        self._log(f"{label}：{err}")
                elif kind == "conn":
                    self.conn_var.set(payload)
                    self.conn_status = {}
                elif kind == "refresh":
                    self._refresh_tree()
                elif kind == "clear_secret":
                    self.secret_entry.delete(0, "end")
                    self.cert_pass_entry.delete(0, "end")
                elif kind == "idle":
                    self._set_busy(False)
        except queue.Empty:
            pass
        if self.dirty:
            self.dirty = False
            self._recompute()
        self.after(200, self._poll_queue)

    def _apply_trade(self, kind, symbol, price, volume, trade_time):
        target = None
        if kind == "stock":
            target = next((p for p in self.products
                           if p.underlying_symbol == symbol), None)
            if target is not None:
                target.spot.price = price
                target.spot.volume = volume
                target.spot.trade_time = trade_time
                target.spot.source = "即時"
        else:
            target = next((p for p in self.products
                           if p.contract_symbol == symbol), None)
            if target is not None:
                target.future.price = price
                target.future.volume = volume
                target.future.trade_time = trade_time
                target.future.source = "即時"
        if target is not None:
            self.dirty = True

    def _recompute(self):
        if not self.products:
            self.rows = []
            self._refresh_tree()
            return
        filters = self._read_filters()
        self.rows = rank_products(self.products, filters, top_n=10)
        self._refresh_tree()

    def _refresh_tree(self):
        for item in self.tree.get_children():
            self.tree.delete(item)
        selected_item = None
        for i, r in enumerate(self.rows, start=1):
            p = r.product
            item = self.tree.insert("", "end", values=(
                i, f"{p.underlying_symbol} {p.underlying_name}".strip(),
                p.product_symbol, p.contract_symbol,
                p.settlement_date.isoformat() if p.settlement_date else "-",
                f"{r.days} 天",
                f"{p.spot.price:,.2f}" if p.spot.price is not None else "-",
                f"{p.future.price:,.2f}" if p.future.price is not None else "-",
                f"{r.spread:,.2f}",
                f"{r.annualized_pct:,.2f}%",
                f"{r.net_profit:,.0f}",
                f"{r.invested:,.0f}",
            ))
            if p.contract_symbol and p.contract_symbol == self.selected_contract:
                selected_item = item
        if selected_item is not None:
            self.tree.selection_set(selected_item)
            idx = self.tree.index(selected_item)
            self._set_detail(self.rows[idx])
        else:
            self._set_detail(None)

    def on_select_row(self, _event):
        sel = self.tree.selection()
        if not sel:
            return
        idx = self.tree.index(sel[0])
        if 0 <= idx < len(self.rows):
            self.selected_contract = self.rows[idx].product.contract_symbol
            self._set_detail(self.rows[idx])

    def _set_detail(self, row):
        self.detail_text.configure(state="normal")
        self.detail_text.delete("1.0", "end")
        if row is None:
            self.detail_text.insert("end", "點選排行中的一筆，查看股數、口數、成本、淨利與行情時間。")
        else:
            p = row.product
            def qt(q):
                t = q.trade_time or "—"
                return f"{q.source} {t}"
            text = (
                f"{p.underlying_symbol} {p.underlying_name}｜期貨商品 {p.product_symbol}（契約乘數 {p.contract_size:,} 股）\n"
                f"合約 {p.contract_symbol}｜結算日 {p.settlement_date}（{row.days} 天後）\n"
                f"現貨價 {p.spot.price:,.2f}（{qt(p.spot)}）｜期貨價 {p.future.price:,.2f}（{qt(p.future)}）｜價差 {row.spread:,.2f}\n"
                f"避險部位：{row.shares:,} 股＝期貨 {row.fut_contracts} 口＋現貨 {row.spot_lots} 張\n"
                f"價差毛利 {row.gross_profit:,.0f} 元｜成本 {row.total_cost:,.0f} 元"
                f"（現貨手續費 {row.spot_fee:,.0f}＋期貨單邊手續費 {row.fut_fee:,.0f}）｜預估淨利 {row.net_profit:,.0f} 元\n"
                f"投入資金 {row.invested:,.0f} 元（現貨 {row.spot_amount:,.0f}＋保證金 {row.margin:,.0f}）｜"
                f"年化報酬率 {row.annualized_pct:,.2f}%"
            )
            self.detail_text.insert("end", text)
        self.detail_text.configure(state="disabled")


def main():
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()
