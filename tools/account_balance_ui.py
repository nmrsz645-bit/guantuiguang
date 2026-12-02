"""The balance table shared by the desktop and source launchers."""

import json
import threading
from queue import Empty, SimpleQueue
from time import monotonic_ns
from tkinter import font, ttk

from account_balance import BalanceResult, balance_targets, refresh_balances


REFRESH_INTERVAL_MS = 30_000
REQUEST_SPACING_SECONDS = 1.05
NS_PER_MS = 1_000_000
NS_PER_SECOND = 1_000_000_000


class BalancePanel(ttk.LabelFrame):
    def __init__(self, parent, data_root, normalize_accounts, *, auto_refresh=True):
        super().__init__(parent, text="账户余额", padding=(10, 6, 10, 8))
        self.data_root = data_root
        self.normalize_accounts = normalize_accounts
        self.auto_refresh = auto_refresh
        self.targets = []
        self.results = {}
        self.last_balances = {}
        self.pending = set()
        self.inbox = SimpleQueue()
        self.config_error = ""
        self.retry_until_ns = 0
        self.refresh_timer = None
        self.poll_timer = None
        self.closed = threading.Event()
        self.bind("<Destroy>", self.cancel_refresh)

        toolbar = ttk.Frame(self)
        toolbar.pack(fill="x", pady=(0, 6))
        self.note = ttk.Label(toolbar)
        self.note.pack(side="left")
        self.refresh_button = ttk.Button(toolbar, text="刷新余额", command=self.refresh)
        self.refresh_button.pack(side="right")

        table = ttk.Frame(self)
        table.pack(fill="both", expand=True)
        self.columns = (
            ("account", "主账户", 110, "w"),
            ("advertiser", "投放账户 ID", 166, "w"),
            ("available", "可用余额", 92, "e"),
            ("total", "总余额", 92, "e"),
            ("time", "余额查询时间", 142, "center"),
            ("status", "状态", 170, "w"),
        )
        self.table_font = font.nametofont("TkDefaultFont", root=self)
        self.tree = ttk.Treeview(table, columns=[column[0] for column in self.columns], show="headings", height=7)
        for name, heading, width, anchor in self.columns:
            self.tree.heading(name, text=heading, anchor=anchor)
            self.tree.column(name, width=width, anchor=anchor)
        vertical = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        horizontal = ttk.Scrollbar(table, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        self.reload_accounts()
        self.schedule_refresh(0)

    def reload_accounts(self):
        try:
            config = json.loads((self.data_root / "config.json").read_text(encoding="utf-8-sig"))
            if not isinstance(config, dict):
                raise ValueError("Expected a configuration object")
            normalized = self.normalize_accounts(config) if config.get("account_source") == "text_files" else None
            targets = balance_targets(config, normalized)
            error = ""
        except FileNotFoundError:
            targets, error = [], ""
        except (OSError, RuntimeError, TypeError, ValueError):
            targets, error = [], "账户列表读取失败，请检查账户配置。"
        changed = targets != self.targets or error != self.config_error
        self.targets, self.config_error = targets, error
        keys = {target.key for target in targets if target.enabled}
        self.results = {key: result for key, result in self.results.items() if key in keys}
        self.last_balances = {key: result for key, result in self.last_balances.items() if key in keys}
        if changed or not targets:
            self.render()

    def row_balance(self, target):
        if not target.enabled:
            return BalanceResult(), "已停用"
        previous = self.last_balances.get(target.key)
        result = self.results.get(target.key, BalanceResult())
        if target.key in self.pending:
            return previous or BalanceResult(), "更新中 · 上次余额" if previous else "查询中…"
        if previous is not None and result.available is None and result.total is None:
            return previous, f"上次余额 · {result.status}"
        return result, result.status

    def render(self):
        x_position, y_position = self.tree.xview()[0], self.tree.yview()[0]
        widths = [max(width, self.table_font.measure(heading) + 16) for _, heading, width, _ in self.columns]
        self.tree.delete(*self.tree.get_children())
        for target in self.targets:
            result, status = self.row_balance(target)
            values = (
                target.account_name,
                target.advertiser_id,
                result.available or "—",
                result.total or "—",
                result.checked_at or "—",
                status,
            )
            self.tree.insert("", "end", values=values)
            for index, value in enumerate(values):
                widths[index] = max(widths[index], self.table_font.measure(value) + 16)
        for (name, _, _, _), width in zip(self.columns, widths):
            self.tree.column(name, width=width, minwidth=width)
        self.tree.xview_moveto(x_position)
        self.tree.yview_moveto(y_position)
        if self.pending:
            note = f"正在查询余额，剩余 {len(self.pending)} 个账户…"
        elif self.cooldown_ms():
            note = "接口限频，稍后自动恢复查询。"
        elif self.config_error:
            note = self.config_error
        elif any(target.enabled for target in self.targets):
            note = f"共 {len(self.targets)} 个投放账户 · 每轮结束后约 {REFRESH_INTERVAL_MS // 1000} 秒自动刷新"
        elif self.targets:
            note = "投放账户均已停用。"
        else:
            note = "暂无投放账户，请先打开“账户配置”添加。"
        self.note.configure(text=note)
        can_refresh = any(target.enabled for target in self.targets) and not self.pending and not self.cooldown_ms()
        self.refresh_button.state(["!disabled"] if can_refresh else ["disabled"])

    def cooldown_ms(self):
        remaining_ns = self.retry_until_ns - monotonic_ns()
        return max(0, (remaining_ns + NS_PER_MS - 1) // NS_PER_MS)

    def schedule_refresh(self, delay_ms):
        if self.refresh_timer is not None:
            self.after_cancel(self.refresh_timer)
            self.refresh_timer = None
        if self.auto_refresh and not self.closed.is_set():
            self.refresh_timer = self.after(delay_ms, self.run_scheduled_refresh)

    def run_scheduled_refresh(self):
        self.refresh_timer = None
        self.refresh()

    def refresh(self):
        if self.pending or self.closed.is_set():
            return
        remaining = self.cooldown_ms()
        if remaining:
            self.schedule_refresh(min(remaining, REFRESH_INTERVAL_MS))
            return
        self.reload_accounts()
        targets = [target for target in self.targets if target.enabled]
        if not targets:
            self.render()
            self.schedule_refresh(REFRESH_INTERVAL_MS)
            return
        if self.refresh_timer is not None:
            self.after_cancel(self.refresh_timer)
            self.refresh_timer = None
        self.pending = {target.key for target in targets}
        self.render()
        threading.Thread(target=self.query, args=(targets,), daemon=True).start()
        self.poll_timer = self.after(100, self.poll)

    def query(self, targets):
        for index, target in enumerate(targets):
            if self.closed.is_set() or (index and self.closed.wait(REQUEST_SPACING_SECONDS)):
                return
            try:
                result = refresh_balances([target], self.data_root)[target.key]
            except Exception:
                result = BalanceResult(status="查询失败，请稍后重试")
            finished = index + 1 == len(targets) or result.retry_after_seconds > 0
            self.inbox.put((target.key, result, finished))
            if finished:
                return

    def poll(self):
        self.poll_timer = None
        active = {target.key for target in self.targets if target.enabled}
        updated = False
        finished = False
        while True:
            try:
                key, result, finished = self.inbox.get_nowait()
            except Empty:
                break
            self.pending.discard(key)
            if result.retry_after_seconds:
                self.retry_until_ns = monotonic_ns() + result.retry_after_seconds * NS_PER_SECOND
                for skipped in self.pending & active:
                    self.results[skipped] = BalanceResult(status="本轮暂停查询（接口限频）")
                self.pending.clear()
            if key in active:
                self.results[key] = result
                if result.available is not None or result.total is not None:
                    self.last_balances[key] = result
            updated = True
            if finished:
                break
        if updated:
            self.render()
        if finished:
            remaining = self.cooldown_ms()
            self.schedule_refresh(min(remaining, REFRESH_INTERVAL_MS) if remaining else REFRESH_INTERVAL_MS)
        else:
            self.poll_timer = self.after(100, self.poll)

    def cancel_refresh(self, event):
        if event.widget is not self:
            return
        self.closed.set()
        for timer in (self.refresh_timer, self.poll_timer):
            if timer is not None:
                self.after_cancel(timer)
