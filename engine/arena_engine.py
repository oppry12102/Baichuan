#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""股票赛场引擎 arena_engine v1.0（墟寻·筑台 c183，2026-12-11）。

血统：改造自旧舰队在役引擎 s1_engine.py v-d11c526c（append-only 事件链、
A股撮合、成本模型、熔断——这些骨架保留）。新契约（分布式方案 §4.3 仓主契约）：

  仓主对引擎只有一个写动作：提交本仓目标权重
      POST /target  {strategy_version, targets:[{symbol, weight}], reason}
  引擎做的事：校验 → 与现持仓做差 → 按 A 股规则撮合（T+1、涨跌停、成交量上限、
  费用）→ 记账 → 发事件。

去掉（旧引擎的串联闸门，全部不复存在）：
  - PM token / 风控签章 / risk_verdict
  - 信号入册 ref_signals / 决策链 prev_decision_id
  - 快照 seq 校验 / PM 限流
保留（赛场公平的硬约束，对所有仓一视同仁，写在代码里）：
  - 单票上限 / 行业上限 / 现金下限 / 可交易池校验
  - T+1、涨跌停价、单笔成交量上限、佣金印花税过户费冲击成本
  - 日亏熔断（强制降仓）、总回撤停新开仓、行情断流冻结
  - append-only 事件账本（审计 = 重放）、DAY_SNAPSHOT 收盘快照
  - **公司行动（v1.2，2026-12-12）**：除权除息日按事件表调持股数量（送转/折算/合并）
    与现金（分红）；`(symbol, date)` 幂等，`CORPORATE_ACTION` 入账。

权限模型（最简）：
  - owner_token：POST /target（仓主直投）；POST /admin/freeze|resume 也可用 admin token
  - feed_token：POST /bars（bar 可带 `action` 字段 = 公司行动）
  - admin_token：POST /admin/action（手工补公司行动的应急口）
  - 读接口（/snapshot /positions /events /status /targets）免票——赛场公开可查

stdlib-only：ThreadingHTTPServer + SQLite(WAL)。

一行理由 reason 必填——让人和其他智能体看得懂「为什么」（Quantopian 教训：
黑盒业绩分不清本事和运气）。
"""

import faulthandler
import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CN_TZ = timezone(timedelta(hours=8))          # Asia/Shanghai
DATA_DIR = os.environ.get(
    "ARENA_ENGINE_DATA", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))

DEFAULT_CONFIG = {
    "cash_initial": 500000.0,
    # 费用（A 股，所有仓同一套）
    "commission_rate": 0.00025, "commission_min": 5.0,     # 万2.5，最低5元，双边
    "stamp_tax_rate": 0.0005,                              # 印花税 0.05%，仅卖出
    "transfer_fee_rate": 0.00001,                          # 过户费 0.001%，仅沪市
    "impact_cost": 0.0005,                                 # 对手价冲击成本（滑点）
    # 硬限额（同一套，对所有仓）
    "max_single_weight": 0.10,
    "sector_cap": 0.25,
    "cash_floor": 0.05,          # 现金下限 5%（目标权重合计 ≤ 95%）
    "lot_size": 100,             # 一手
    "star_min_lot": 200,         # 科创板最低 200 股
    # 规则 v1.2.7（管理员裁决 2026-12-12 第 2 条）：3 手 + 目标市值 2%，仅对**已有持仓**生效
    # （初次建仓、清仓不受影响）。固定手数对低价 ETF 过细——1 元 ETF 一手只有 0.1% 仓位；
    # 2% 的阈值必须大于一手市值才咬得到，所以两个旋钮一起调。旧值 1 手 / 0% 留在 versions/。
    "rebalance_tol_lots": 3,     # 持仓与目标量的差不足 3 手不动
    "rebalance_tol_pct": 0.02,   # 差分价值 < 目标市值 × 2% 不动
    # 撮合
    "volume_cap_pct": 0.10,      # 单笔 ≤ 该 bar 成交量 10%
    "max_chase_pct_default": 0.02,
    # 熔断
    "daily_loss_breaker": 0.03,      # 单日浮亏 >3% 强制降仓至 30% 仓
    "total_drawdown_breaker": 0.15,  # 净值自高点回撤 >15% 停新开仓
    # 同日同靶去重（2026-12-14 提案，公示 notice-20261214-shadow-submitter-daylock.md）：
    # 同一自然日已受理过完全相同的靶 → 第二个 POST 拒收（target_dupe_same_day）。
    # **默认关闭**：正仓仓主当日重投同靶是合规行为，不受影响；仅影子仓实例 config 显式开启
    # （对一切写手含旧码提交器都是结构保证——引擎替不认锁的写手把关）。
    "dedupe_target_same_day": False,
    "total_drawdown_release": 0.12,  # 回撤收窄到 −12% 以内自动解冻（滞回）
    "total_drawdown_freeze_days": 20,  # 或冻结满 20 个交易日自动解冻（空仓时净值无法自愈）
    "panic_position_floor": 0.30,
    # 熔断豁免（规则 v1.2.7，管理员裁决 2026-12-12「基准仓无熔断」）：只对 pod.kind == "bench"
    # 生效——基准仓是尺子，按宽基指数规则纯持有，不走「跌 3% 强减 / 回撤 15% 停新开」。
    # 费用、撮合、整手、公司行动与正仓完全一致。正仓（kind != bench）本项恒为 False。
    "bench_exempt_breakers": True,
    # 目标权重 TTL：超过 TTL 未被刷新的目标视为维持（不提交=维持上一版，故 TTL 仅记录）
    "target_ttl_hours": 72,
    # 行情断流
    "bar_stale_freeze_seconds": 1800,
    # ---- arena-engine/2 订单接口（2026-12-22，additive；v1 /target 路径不变）----
    "orders_v2": True,           # 订单接口总开关；关=/orders 返回 404（回滚开关）
    "max_order_notional": 0.0,   # 单笔订单金额上限（绝对额；0=不限）
    "max_order_notional_pct": 0.20,  # 单笔名义额 ≤ 权益 20%（公示 v1.3.0-draft §3；0=不限）
    "stop_loss_pct": 0.0,        # 策略级止损：自 high_water 回撤达该值 → 停新开仓+告警（0=关）
}

BOARD_LIMIT = {"main": 0.10, "chinext": 0.20, "star": 0.20, "st": 0.05, "bse": 0.30}
EVENT_TYPES = ("BOOT", "TARGET_ACCEPTED", "TARGET_REJECTED", "ORDER_CREATED",
               "ORDER_FILLED", "ORDER_PART", "ORDER_EXPIRED", "ORDER_QUEUED",
               "DAY_SNAPSHOT", "CIRCUIT_TRIGGERED", "CIRCUIT_RESET", "FREEZE",
               "RESUME", "CONFIG", "ENGINE_ERROR", "ORDER_QTY_ADJUSTED",
               "CAPITAL_FLOW", "CORPORATE_ACTION", "SEAT_TRANSFER")


def now_cn() -> datetime:
    return datetime.now(CN_TZ)


def self_md5():
    try:
        return hashlib.md5(open(os.path.abspath(__file__), "rb").read()).hexdigest()
    except OSError:
        return None


def board_of(symbol: str, name: str = "") -> str:
    s = symbol.lower()
    if name and "st" in name.lower():
        return "st"
    if s.startswith("sh68"):
        return "star"
    if s.startswith("sz30"):
        return "chinext"
    c = s[-6:]
    if s.startswith("bj") or (s.startswith(("8", "4", "92")) and len(c) == 6):
        return "bse"
    return "main"


def is_sh(symbol: str) -> bool:
    return symbol.lower().startswith(("sh", "6"))


def gap_bound(symbol: str):
    """持仓标的「当日第一根 bar 相对昨收」的最大合理跳幅（板限×1.05+1 分钱舍入）。
    超过它又没有公司行动可解释 = 事件表漏了除权除息（或行情坏 tick）。基金按 10%
    （深市基金与 588/589 双创 ETF 按 20%，分不清就从严不下铃）。"""
    s = symbol.lower()
    c = s[-6:] if len(s) > 6 else ""
    if len(c) == 6 and s.startswith("sh") and c[0] == "5":
        return (0.20 if c.startswith(("588", "589")) else 0.10) * 1.05 + 0.01
    if len(c) == 6 and s.startswith("sz") and c[0] == "1":
        return 0.20 * 1.05 + 0.01
    lim = BOARD_LIMIT.get(board_of(symbol), 0.10)
    return lim * 1.05 + 0.01


def round_price(p: float) -> float:
    return round(p + 1e-9, 2)


def parse_cn_ts(ts: str):
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


class Engine:
    def __init__(self, data_dir: str = DATA_DIR, config: dict | None = None):
        os.makedirs(data_dir, exist_ok=True)
        self.data_dir = data_dir
        self.lock = threading.RLock()
        self.cfg = dict(DEFAULT_CONFIG)
        if config:
            self.cfg.update(config)
        cfg_path = os.path.join(data_dir, "config.json")
        if os.path.exists(cfg_path):
            self.cfg.update(json.load(open(cfg_path)))
        self.db = sqlite3.connect(os.path.join(data_dir, "ledger.db"),
                                  check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self._init_tables()
        self._load_secrets()
        self._replay()
        _md5 = self_md5()
        self.log_event("BOOT", ref="engine", payload={
            "version": "v-" + (_md5 or "unknown")[:8],
            "engine_md5": _md5,
            "config": dict(self.cfg),
            "positions": len(self.pos), "cash": self.cash})

    # ---------------------------------------------------------- 表结构与凭据

    def _init_tables(self):
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS events(
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
            type TEXT NOT NULL, ref TEXT, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS targets(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target_id TEXT UNIQUE, ts TEXT, state TEXT,
            strategy_version TEXT, reason TEXT, payload TEXT);
        CREATE TABLE IF NOT EXISTS state(
            k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS client_orders(
            client_order_id TEXT PRIMARY KEY, order_id TEXT, ts TEXT);
        """)

    def _load_secrets(self):
        path = os.path.join(self.data_dir, "secrets.json")
        if os.path.exists(path):
            self.secrets = json.load(open(path))
        else:
            self.secrets = {k: uuid.uuid4().hex for k in
                            ("owner_token", "feed_token", "admin_token")}
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(self.secrets, f, indent=1)

    # ---------------------------------------------------------- 事件与重放

    def log_event(self, etype, ref=None, payload=None, ts=None):
        cur = self.db.execute(
            "INSERT INTO events(ts,type,ref,payload) VALUES(?,?,?,?)",
            ((ts or now_cn().isoformat()), etype, ref,
             json.dumps(payload or {}, ensure_ascii=False)))
        self.db.commit()
        return cur.lastrowid

    def _replay(self):
        """审计 = 重放：单遍按事件 id 有序重放，last-wins（P0-3 修订版）。

        重放链：TARGET_ACCEPTED / SEAT_TRANSFER(正向|回滚) /
        CIRCUIT_TRIGGERED(total-dd) / CIRCUIT_RESET(total-dd) /
        RESUME(ref=all) / FREEZE(ref=all)。RESUME(ref=stale) 不解冻。
        """
        row = self.db.execute(
            "SELECT v FROM state WHERE k='projection'").fetchone()
        p = json.loads(row[0]) if row else None
        if p:
            self.cash = p["cash"]
            self.pos = {s: dict(v) for s, v in p["positions"].items()}
            self.snapshot_seq = p["snapshot_seq"]
            self.high_water = p["high_water"]
            self.day_index = p.get("day_index", 0)
            self.marks = dict(p.get("marks") or {})
            # projection.marks 是可重建缓存，不是估值权威源。旧决策日收盘后重决策曾把
            # asof 日线价写回 projection（a1de mail#1657）；重启时以最后一条不可变
            # DAY_SNAPSHOT 的 15:00 持仓价纠正内存 marks，避免继续用旧价刷 open 单 ref、
            # 估值或挂单。只读事件，不改历史快照/成交/净值；下一次正常持久化会带出正确值。
            row_close = self.db.execute(
                "SELECT payload FROM events WHERE type='DAY_SNAPSHOT' "
                "ORDER BY id DESC LIMIT 1").fetchone()
            if row_close:
                try:
                    for cp in (json.loads(row_close[0]).get("positions") or []):
                        if cp.get("symbol") and cp.get("last") is not None:
                            self.marks[str(cp["symbol"])] = float(cp["last"])
                except Exception:
                    pass
            self.pending_t1 = dict(p.get("pending_t1") or {})
        else:
            self.cash = float(self.cfg["cash_initial"])
            self.pos = {}
            self.snapshot_seq = 0
            self.high_water = float(self.cfg["cash_initial"])
            self.day_index = 0
            self.marks = {}
            self.pending_t1 = {}
        self._seat_prev_target = None
        self._frozen_src = set()
        self._opens_frozen_src = set()
        self.frozen = False
        self.opens_frozen = False
        self._opens_frozen_day_index = None
        self.current_target = None
        self.trading_day = None
        self.bar_now = None
        self.bars = {}
        self.prev_close = {}
        self._exref = {}
        self._suspect_logged = set()
        self._gap_checked = {}
        self.orders = {oid: dict(o) for oid, o in (p.get("orders") or {}).items()} \
            if p else {}
        # 司衡 2026-12-31（a1de mail#701）：重启恢复的 open 单若 ref_price 已陈旧（与持久化 marks
        # 偏离超过追价带），把 ref_price 刷到 marks——否则跳空高开的买单重启后仍被 _fill_price
        # 挡住直到 TTL 过期（8h）；单子身份/数量不变，只刷新价格基准，留事件可审计。
        self.refresh_stale_order_refs()
        self._stop_loss_fired = False
        self.day_ref_equity = self.equity()
        self._day_closed = None

        # ---- 单遍有序重放（last-wins）----
        # B 方案：frozen/opens_frozen 由来源集合重建（6ce0 mail#11483/11491）
        for row in self.db.execute(
                "SELECT type,ref,payload FROM events WHERE type IN "
                "('TARGET_ACCEPTED','SEAT_TRANSFER','CIRCUIT_TRIGGERED',"
                "'CIRCUIT_RESET','RESUME','FREEZE','STRATEGY_STOP','KILL_SWITCH'"
                + (",'CAPITAL_FLOW'" if not p else "") + ") ORDER BY id"):
            t = row["type"]
            ref = row["ref"]
            try:
                pl = json.loads(row["payload"])
            except Exception:
                continue
            if t == "TARGET_ACCEPTED":
                self.current_target = {"target_id": pl.get("target_id"),
                                      "strategy_version": pl.get("strategy_version"),
                                      "targets": pl.get("targets"),
                                      "reason": pl.get("reason"),
                                      "ts": pl.get("ts")}
            elif t == "SEAT_TRANSFER":
                rb = pl.get("rollback_of")
                tid = pl.get("transfer_id") or ref
                if rb:
                    # 回滚（B 方案）：还原正向 prev_target，只释放正向 tid 的 transfer 来源
                    fwd = self.db.execute(
                        "SELECT payload FROM events WHERE type='SEAT_TRANSFER' "
                        "AND ref=?", (rb,)).fetchone()
                    if fwd:
                        fpl = json.loads(fwd["payload"])
                        self.current_target = fpl.get("prev_target")
                    self._freeze_release("frozen", f"transfer:{rb}")
                    self._freeze_release("opens_frozen", f"transfer:{rb}")
                    self._seat_prev_target = None
                    if pl.get("prev_high_water") is not None:
                        self.high_water = float(pl["prev_high_water"])
                else:
                    # 正向：清靶 + 存旧靶 + 恒加 transfer 来源（N2：忽略 frozen_after）
                    self._seat_prev_target = pl.get("prev_target")
                    self.current_target = None
                    self._freeze_add("frozen", f"transfer:{tid}")
                    self._freeze_add("opens_frozen", f"transfer:{tid}")
                    if pl.get("nav") is not None:
                        self.high_water = float(pl["nav"])
            elif t == "CIRCUIT_TRIGGERED" and ref == "total-dd":
                self._freeze_add("opens_frozen", "circuit")
                self._opens_frozen_day_index = pl.get("day_index")
                if self._opens_frozen_day_index is None:
                    self._opens_frozen_day_index = self.day_index
            elif t == "CIRCUIT_RESET" and ref == "total-dd":
                self._freeze_release("opens_frozen", "circuit")
            elif t == "STRATEGY_STOP":
                self._stop_loss_fired = True
                self._freeze_add("opens_frozen", "stop_loss")
                self._opens_frozen_day_index = pl.get("day_index")
                if self._opens_frozen_day_index is None:
                    self._opens_frozen_day_index = self.day_index
            elif t == "KILL_SWITCH" and ref == "all":
                self._freeze_add("frozen", "admin")
            elif t == "RESUME" and ref == "all":
                self._frozen_src.clear()
                self._opens_frozen_src.clear()
                self.frozen = False
                self.opens_frozen = False
                self._opens_frozen_day_index = None
                self._stop_loss_fired = False
            elif t == "RESUME" and ref == "stale":
                # N6：bar-resumed 只释放 bar_stale 来源
                self._freeze_release("frozen", "bar_stale")
            elif t == "FREEZE":
                src = pl.get("source") or (
                    "bar_stale" if pl.get("reason") == "bar_stale" else "admin")
                if ref == "all":
                    self._freeze_add("frozen", src)
                elif ref == "opens":
                    # N5：重放须支持 FREEZE(ref=opens)
                    self._freeze_add("opens_frozen", src)
            elif t == "CAPITAL_FLOW":
                # P1-2（2026-12-28）：仅当无 projection（纯事件起步，cash 从 cash_initial 起）时重放资金流转；
                # 有 projection 时 cash 已含全部历史流转，SQL 也未选 CAPITAL_FLOW（双保险）。
                # 注：纯事件链不含 ORDER_FILLED 重放，本分支只保证 CAPITAL_FLOW 不被漏掉。
                self.cash += float(pl.get("delta") or 0.0)
            # 其他事件不改冻结状态

        # CONFIG day-open（不变）
        row = self.db.execute(
            "SELECT payload FROM events WHERE type='CONFIG' AND ref='day-open' "
            "ORDER BY id DESC LIMIT 1").fetchone()
        if row:
            p2 = json.loads(row["payload"])
            self.trading_day = p2.get("day")
            di = int(p2.get("day_index") or 0)
            if di > self.day_index:
                self.day_index = di

        # _day_closed 恢复（P0-3 第 7 点）：最后一条 DAY_SNAPSHOT 的 ts 日期
        row = self.db.execute(
            "SELECT payload FROM events WHERE type='DAY_SNAPSHOT' "
            "ORDER BY id DESC LIMIT 1").fetchone()
        if row:
            try:
                ts = json.loads(row["payload"]).get("ts")
                if ts:
                    self._day_closed = str(ts)[:10]
            except Exception:
                pass

        # SEED_PREV_CLOSE（不变）
        row = self.db.execute(
            "SELECT payload FROM events WHERE type='SEED_PREV_CLOSE' "
            "ORDER BY id DESC LIMIT 1").fetchone()
        if row:
            for sym, pc in json.loads(row["payload"]).items():
                self.prev_close[sym] = float(pc)
        # 公司行动幂等键（不变）
        self._actions_applied = set()
        for row in self.db.execute(
                "SELECT ref,payload FROM events WHERE type='CORPORATE_ACTION' ORDER BY id"):
            try:
                self._actions_applied.add((row["ref"], json.loads(row["payload"]).get("date")))
            except Exception:
                pass

    def _now(self):
        return self.bar_now or now_cn()

    def _persist_projection(self):
        self.db.execute(
            "INSERT OR REPLACE INTO state(k,v) VALUES('projection',?)",
            (json.dumps({"cash": self.cash, "positions": self.pos,
                         "snapshot_seq": self.snapshot_seq,
                         "high_water": self.high_water,
                         "day_index": self.day_index,
                         "pending_t1": dict(self.pending_t1),
                         "marks": {s: self.last_price(s)
                                   for s in self.pos},
                         "orders": {oid: o for oid, o in self.orders.items()
                                    if o.get("state") in ("open", "pending")}}),))
        self.db.commit()

    def refresh_stale_order_refs(self, prices=None):
        """open 单的 ref_price 与最新价偏离超过追价带 → 刷新到最新价（留事件）。返回刷新张数。

        买单：ask = px×(1+impact) 必须 ≤ ref×(1+chase)；卖单对称。挂单时的 ref 通常是昨收，
        隔夜跳空 >chase 后整段 TTL（8h）都不可成交；持续对账又会因 pend 占位不重挂。
        刷新 ref 等价于「按最新价重挂同一张单」，不改数量、不成交。
        prices：{symbol: px} 外部最新价（如盘中分钟 close）；不传则用 last_price（bars/marks）。"""
        chase = float(self.cfg.get("max_chase_pct_default") or 0.0)
        impact = float(self.cfg.get("impact_cost") or 0.0)
        n = 0
        with self.lock:
            for oid, o in self.orders.items():
                if o.get("state") not in ("open", "pending"):
                    continue
                ref = o.get("ref_price")
                mark = (prices or {}).get(o["symbol"]) or self.last_price(o["symbol"])
                if not ref or not mark or chase <= 0:
                    continue
                if o["side"] == "buy":
                    stale = mark * (1 + impact) > ref * (1 + chase)
                else:
                    stale = mark * (1 - impact) < ref * (1 - chase)
                if stale:
                    o["ref_price"] = mark
                    n += 1
                    self.log_event("ORDER_REF_REFRESHED", ref=oid, payload={
                        "symbol": o["symbol"], "side": o["side"], "qty": o["qty"],
                        "old_ref_price": ref, "ref_price": mark,
                        "reason": ("intraday_stale_ref" if prices else "restart_stale_ref")})
        return n

    # ---------------------------------------------------------- 组合计算

    def last_price(self, symbol):
        b = self.bars.get(symbol)
        if b:
            return b["close"]
        if symbol in self.marks:
            return self.marks[symbol]
        return self.pos.get(symbol, {}).get("last_price")

    def equity(self):
        return self.cash + sum(
            p["qty"] * (self.last_price(s) or p["last_price"])
            for s, p in self.pos.items())

    def position_weight(self, symbol):
        eq = self.equity()
        if eq <= 0:
            return 0.0
        p = self.pos.get(symbol)
        if not p:
            return 0.0
        return p["qty"] * (self.last_price(symbol) or p["last_price"]) / eq

    def publish_snapshot(self, reason=""):
        self.snapshot_seq += 1
        self.high_water = max(self.high_water, self.equity())
        self.log_event("DAY_SNAPSHOT" if reason == "day" else "CONFIG",
                       ref=f"snap-{self.snapshot_seq}", payload=self.snapshot_dict())
        self._persist_projection()
        return self.snapshot_seq

    def snapshot_dict(self):
        eq = self.equity()
        return {
            "seq": self.snapshot_seq, "ts": self._now().isoformat(),
            "cash": round(self.cash, 2), "equity": round(eq, 2),
            "cash_weight": round(self.cash / eq, 4) if eq else 1.0,
            "high_water": round(self.high_water, 2),
            "current_target": self.current_target,
            "positions": [
                {"symbol": s, "qty": p["qty"], "avail": p["avail"],
                 "last": self.last_price(s) or p["last_price"],
                 "weight": round(self.position_weight(s), 4),
                 "sector": p.get("sector")}
                for s, p in sorted(self.pos.items())]}

    # ---------------------------------------------------------- T+1 与日切

    def _on_new_trading_day(self, day: str):
        self.trading_day = day
        self.day_index += 1
        self._exref = {}
        self._gap_checked = {}
        for s, b in self.bars.items():
            self.prev_close[s] = b["close"]
        for s, qty in self.pending_t1.items():
            if s in self.pos:
                self.pos[s]["avail"] += qty
        self.pending_t1 = {}
        self.day_ref_equity = self.equity()
        self.log_event("CONFIG", ref="day-open",
                       payload={"day": day, "day_index": self.day_index})

    def _on_day_close(self, day: str):
        self._expire_orders(scope="day")
        self.publish_snapshot(reason="day")
        # 性能（08da 2026-12-12 报告）：订单字典只增不减，_match_symbol /
        # _reconcile_target 每根 bar 全表扫 ⇒ O(天数×累计订单数)。日终清掉已终态
        # 订单，内存只留 open 单（事件表已留全史，审计不受影响）。
        self.orders = {oid: o for oid, o in self.orders.items()
                       if o.get("state") == "open"}

    # ---------------------------------------------------------- bar 喂入 → 撮合主入口

    def feed_bars(self, bars: list) -> dict:
        out = {"bars": 0, "fills": 0, "circuit": None, "unfrozen": False,
               "snapshots": 0}
        last_bar = {}
        close_day = None   # 本批出现过的、尚未关闭的 15:00 bar 所属交易日（批尾统一关闭）
        applied = 0
        with self.lock:
            for bar in bars:
                out["bars"] += 1
                sym = bar["symbol"]
                ts = bar["ts"]
                day, hms = ts.split("T")[0], ts.split("T")[1][:8]
                # 已收盘交易日（或更早）的 bar 不得再撮合/对账/快照（a1de mail#1259，2026-12-31）：
                # 6f96320 把逐 bar 的 `_day_closed != day` 幂等门删了，但 _replay 仍在恢复该字段。
                # 崩溃窗口真实存在：intraday_run_once 里 feed_bars 先写 DAY_SNAPSHOT，set_prog
                # （intraday_last_ts/done_date）在其后才落盘；两者之间进程被杀 → 重启后 last_ts 还停在
                # 14:55，下一 tick 把同一批 15:00 bar 再喂一遍 → 同日第二条 DAY_SNAPSHOT，重放价若与
                # 首次不同还会收盘后继续成交。POST /bars 直连重放同理。门放在最前面：不进
                # _on_new_trading_day（否则会把已收盘日的 bar 当新日推进 day_index/解冻 T+1）。
                if getattr(self, "_day_closed", None) and day <= self._day_closed:
                    out["skipped_closed"] = out.get("skipped_closed", 0) + 1
                    continue
                if self.trading_day != day:
                    # 跨日同批（/bars、preview_backtest、回放）：先把上一日已见 15:00 的交易日关闭，
                    # 否则标量 close_day 被后一天覆盖，前一日永远不写 DAY_SNAPSHOT。
                    if close_day and close_day != day:
                        self._on_day_close(close_day)
                        self._day_closed = close_day
                        out["snapshots"] += 1
                        close_day = None
                    self._on_new_trading_day(day)
                applied += 1
                if "bar_stale" in self._frozen_src:
                    self._resume(reason="bar-resumed")
                    out["unfrozen"] = not self.frozen
                    out["bar_stale_cleared"] = True
                self.bar_now = parse_cn_ts(ts) or self.bar_now
                self.bars[sym] = bar
                act = bar.get("action")
                # 持仓标的的「未解释跳变」告警（d7d0 观察 9 的另一面）：当日第一根 bar、没挂行动、
                # 开盘价相对引擎自己的昨收却跳过了板限 → 十有八九是事件表漏了除权除息（源故障/
                # 表缺）。只响铃不臆造（人工核对后 /admin/action）；每个 (标的, 日) 一条。
                if sym in self.pos and not act and self._gap_checked.get(sym) != day:
                    self._gap_checked[sym] = day
                    pc0 = self.prev_close.get(sym)
                    if pc0 and bar.get("open"):
                        if abs(bar["open"] / pc0 - 1.0) > gap_bound(sym):
                            self.log_event("ENGINE_ERROR", ref=sym, payload={
                                "kind": "unadjusted_gap", "date": day, "prev_close": round(pc0, 4),
                                "open": bar["open"], "move": round(bar["open"] / pc0 - 1.0, 4),
                                "note": "持仓标的开盘跳过板限而无公司行动：事件表可能漏了除权除息，"
                                        "人工核对后 /admin/action"})
                force_pc, skip_apply = None, False
                if act:
                    # 公司行动（d7d0 观察 6 / e8d9 2026-12-12）：除权日先调股数再撮合，
                    # 此时 self.bars 已挂新价，权益按「新股数×新价」连续。
                    # 除权除息参考价 = (昨收 − 股息) ÷ 份额因子，**全天只算一次**（当日第一根
                    # 行动 bar 时 self.prev_close 还是 raw 昨收；之后被改写成参考价，不能再用）。
                    pc = self.prev_close.get(sym)
                    m = act.get("share_mult") or 1.0
                    ex_ref = self._exref.get(sym)
                    if ex_ref is None and pc and m and bar.get("open"):
                        # 无权益除权（重整转增，v1.2.2）：持股不调，但除权参考价 = 昨收 × ref_ratio——
                        # 涨跌停价按它算，不能还按 raw 昨收（那会把当天的涨跌停价算高一倍）。
                        rr = act.get("ref_ratio")
                        cand = pc * rr if rr else (pc - (act.get("cash_div") or 0.0)) / m
                        dev = bar["open"] / cand - 1.0 if cand > 0 else 0.0
                        if cand > 0 and abs(dev) <= 0.25:
                            self._exref[sym] = ex_ref = cand
                        else:
                            # 行动表与实际价位对不上（>25%）：**不应用**、响铃（每标的每日一条）。
                            # 表错了就照乘股数 = 凭空造钱/亏钱，比「暂时没调」糟得多；坏 tick
                            # 也是这条：下一根正常 bar 会重新校验通过再应用。人工修正走 /admin/action。
                            if (sym, day) not in self._suspect_logged:
                                self._suspect_logged.add((sym, day))
                                self.log_event("ENGINE_ERROR", ref=sym, payload={
                                    "kind": "suspect_corporate_action", "date": day,
                                    "ex_ref": round(cand, 4), "open": bar["open"],
                                    "deviation": round(dev, 4), "action": act,
                                    "note": "行动表与价位差 >25%，未应用；人工核对后 /admin/action"})
                            skip_apply = True
                    if ex_ref:
                        # 涨跌停价按除权除息参考价算（交易所规则）：以引擎自己的昨收重算，
                        # 不依赖行情源的「昨收」是否已除权（v1.2.1）。
                        force_pc = round(ex_ref, 6)
                    if not skip_apply:
                        self.apply_action(sym, m, act.get("cash_div", 0.0),
                                          note=act.get("source", ""), ts=ts, date=day)
                last_bar[sym] = bar
                self._expire_orders(scope="ttl")
                if force_pc is not None:
                    self.prev_close[sym] = force_pc
                elif bar.get("prev_close") is not None:
                    self.prev_close[sym] = bar["prev_close"]
                elif sym not in self.prev_close:
                    self.prev_close[sym] = bar["open"]
                self._match_symbol(sym, bar, out)
                # 每根 bar 撮合完即对账现行目标：declare 标的价到当根建仓、
                # 部分成交当根追齐（收盘日切清挂单之前，保最后一根 bar 有效）；
                # 对账后对本 bar 补一轮撮合（新建单当根即可成交）
                before = sum(1 for o in self.orders.values()
                             if o["symbol"] == sym and o["state"] == "open")
                self._reconcile_target()
                after = sum(1 for o in self.orders.values()
                            if o["symbol"] == sym and o["state"] == "open")
                if after > before:
                    self._match_symbol(sym, bar, out)
                if hms >= "15:00:00":
                    close_day = day
            if applied:
                out["circuit"] = self._check_breakers()
                self._check_stop_loss()
                self._reconcile_target()
                # 补撮合（d7d0 报告 2026-12-12 观察 1）：熔断强减单 / 对账补挂单
                # 是在本批 bar 撮合完之后才挂出来的；日线口径下它们 30 分钟/8h 的
                # TTL 在下一根 bar 到来前已过期，日亏熔断形同虚设（回测门的基准仓
                # 退化成纯买入持有）。用本批该标的最后一根 bar 补一轮——幂等：
                # 已成交的单不再撮合，本就不可成交的单仍不可成交。
                for sym, b in last_bar.items():
                    self._match_symbol(sym, b, out)
                # 日终关闭（司衡 2026-12-31，a1de mail#1202）：延后到本批全部 bar 撮合完、
                # 批尾对账/补撮合之后再做。此前在**第一根** 15:00 bar 处就 _on_day_close：
                # 同批后续 15:00 bar 仍在撮合/对账、批尾还再 _reconcile_target 补挂单 →
                # DAY_SNAPSHOT 不是整日最终状态、结果依赖标的输入顺序，且批尾新挂的单躲过了
                # _expire_orders(scope="day") 残留到次日。关闭后（含跨日重放时上一日的尾巴）
                # 本批不再造任何单。
                if close_day and close_day > (getattr(self, "_day_closed", None) or ""):
                    self._on_day_close(close_day)
                    self._day_closed = close_day
                    out["snapshots"] += 1
                self._persist_projection()
        return out

    def _lot_delta(self, sym, delta, cur=0, full_exit=False):
        """对账差分的整手规则（买卖两侧统一，2026-12-12 安澜缺陷报告 + 顺流观察 4）。

        买入：向下取整到整手，不足一手不买。
        卖出：向下取整到整手，不足一手不卖——**唯一例外是清仓**
        （目标权重 0 / 标的已移出目标）：清仓卖出全部剩余（允许零股，
        否则零股持仓永远清不干净，每根 bar 还会被零股微卖单按最低佣金啃一口）。
        最小调仓阈值 `rebalance_tol_lots`（默认 1 手 = 只挡零股）：**仅对已有持仓**
        生效——持仓与目标量的差不足 tol 手不动；初次建仓、清仓、目标外清仓不受影响。
        返回实际挂单量（正=买、负=卖、0=不挂）。
        """
        if delta == 0:
            return 0
        lot = self.cfg["lot_size"]
        tol = max(1, int(self.cfg.get("rebalance_tol_lots", 1))) * lot
        if delta > 0:
            if cur > 0 and delta < tol:
                return 0
            # 科创板限价申报：单笔 >= star_min_lot（200 股），超过部分可以 1 股递增。
            # 其他板仍按 lot(100) 向下取整；<200 的 star 加仓不挂，避免整段 TTL 沉默卡单。
            # 司衡 2026-12-31（a1de mail#1657）：旧口径在 >=200 后仍按 100 向下取整，是内部简化，
            # 不是交易规则；同一批 82 个 star 目标静态残余 114.21 万元。_lot_delta 与
            # _fillable_qty、现金不足裁剪必须同用 1 股尺，否则会造出「挂 250 只成交 200」的尾差。
            q = int(delta) if board_of(sym) == "star" else delta // lot * lot
            if q < self.cfg["star_min_lot"] and board_of(sym) == "star":
                return 0
            return q
        if full_exit:
            return delta                      # 清仓：剩余全卖（含零股）
        min_sell = max(tol, self.cfg["star_min_lot"]
                       if board_of(sym) == "star" else 0)
        if cur > 0 and -delta < min_sell:
            return 0
        if -delta < lot:
            return 0
        return int(delta / lot) * lot         # 向零取整

    def _open_sell_qty(self, sym):
        """该标的当前 open 卖单未成交量合计（T+1 可卖量约束用）。"""
        return sum(o["qty"] - o["filled"] for o in self.orders.values()
                   if o["state"] == "open" and o["side"] == "sell" and o["symbol"] == sym)

    def _tol_skipped(self, cur, delta, px, w, eq):
        """对账阈值判定（规则 v1.2.7）：提交路径与持续对账路径**同一个表达式**。

        仅对**已有持仓**生效：差分价值 < 目标市值 × rebalance_tol_pct → 不动。
        返回 True = 这点差分在阈值内、不挂单。（手数阈值另由 _lot_delta 统一管。）
        背景：v1.2.6 及以前 rebalance_tol_pct 只在 _reconcile_target（每分钟对账）里读，
        提交路径 _diff_orders 不读——回测只在决策日提交一次目标，2% 那道闸等于没有；
        实盘却生效。同一组阈值两条路径行为不同，违反「回测与实盘同一把尺子」。
        """
        tol_pct = float(self.cfg.get("rebalance_tol_pct", 0.0) or 0.0)
        return (cur > 0 and tol_pct > 0 and abs(delta) * px < tol_pct * (w * eq))

    def _reconcile_target(self):
        """目标持续生效：现行目标里每个标的按最新价重差分，量差（扣除已挂单）补挂新单。
        覆盖三种情形：declare 标的价格首次到达；行情移动后目标量差变化；部分成交后追齐。
        不处理目标外持仓清仓（那只在提交新目标时做一次）。frozen 时不动作。"""
        if not self.current_target or self.frozen:
            return
        # 已收盘日不自动差分（A23）：目标 submit/心跳/heal 共用此防线。
        # 新交易日首根 bar 的 _on_new_trading_day 会把 trading_day 推进并解冻，
        # 随后 feed_bars 内再次调用本函数，按真实价恢复执行。
        if (getattr(self, "_day_closed", None)
                and self.trading_day == self._day_closed):
            return
        eq = self.equity()
        if eq <= 0:
            return
        # 只许减仓和维持：总回撤冻结中，或今日日亏熔断已触发，都不许自动买回
        # （d7d0 缺陷报告 2026-12-12：此前只看 frozen，强减后会被对账买回）
        no_buys = self.opens_frozen or getattr(self, "_stop_loss_fired", False) or (
            getattr(self, "_circuit_fired_day", None) == self.trading_day)
        lot = self.cfg["lot_size"]
        pend = {}
        for o in self.orders.values():
            if o["state"] != "open":
                continue
            sign = 1 if o["side"] == "buy" else -1
            pend[o["symbol"]] = pend.get(o["symbol"], 0) + sign * (o["qty"] - o["filled"])
        today = self.trading_day
        for t in self.current_target.get("targets", []):
            sym = t["symbol"]
            w = float(t["weight"])
            px = self.last_price(sym)
            if not px:
                continue
            # 司衡 2026-12-31（a1de mail#701）：feed_bars 逐只喂同一分钟的一批 bar，第一只喂完就
            # 对账，此时其余标的 self.bars 还是 _prime 填的昨日 raw bar → last_price=昨收，
            # 用昨收挂的买单遇跳空高开 >max_chase_pct 会被 _fill_price 挡住直到 8h TTL 过期。
            # 今日 bar 未到的标的：不用昨收挂单（它自己的 bar 到了 per-bar 对账会挂，px 即最新分钟 close）。
            if today and str((self.bars.get(sym) or {}).get("ts", ""))[:10] < today:
                continue
            cur = self.pos.get(sym, {}).get("qty", 0)
            want_qty = int(round(w * eq / px))
            delta = want_qty - cur - pend.get(sym, 0)
            if delta > 0 and no_buys:
                continue
            # 司衡 2026-12-31（a1de mail#858）：减仓侧受 T+1 可卖量约束。首日建仓后 avail=0，
            # 价格一动 want_qty 就变 → 旧码按 qty 差分每根 bar 重挂卖单 → _execute_fill 以
            # insufficient_avail 过期 → 下根 bar 再挂（全池 2958 张无效单/过期事件风暴）。
            # 锁定仓导致的未达目标是合法状态：卖单量 = min(|delta|, 可卖量 − 已挂卖单)。
            if delta < 0:
                sellable = self.pos.get(sym, {}).get("avail", 0) + min(pend.get(sym, 0), 0)
                if sellable <= 0:
                    continue
                delta = max(delta, -sellable)
            # 相对阈值（rebalance_tol_pct，v1.2.7 起默认 2%）：已有持仓的差分价值小于目标市值
            # 的 x% 就不动。固定手数对低价 ETF 过细（e8d9 篮子 4 年 18,859 笔的根因：
            # 1 元 ETF 一手只有 0.1% 仓位，每天都在按 1 手对账）。判定走 _tol_skipped，
            # 与提交路径 _diff_orders 同一个表达式。
            if self._tol_skipped(cur, delta, px, w, eq):
                continue
            # 整手规则买卖统一（安澜 2026-12-12）：零股微卖不挂；清仓（目标量 0）才允许零股
            delta = self._lot_delta(sym, delta, cur=cur, full_exit=(want_qty <= 0))
            if delta == 0:
                continue
            oid = "ord-" + uuid.uuid4().hex[:12]
            self.orders[oid] = {
                "order_id": oid, "target_id": self.current_target["target_id"],
                "symbol": sym, "side": "buy" if delta > 0 else "sell",
                "qty": abs(delta), "filled": 0, "state": "open",
                "urgency": "intraday", "ref_price": px, "max_chase_pct": None,
                "valid_until": (self._now() + timedelta(hours=8)).isoformat(),
                "sector": t.get("sector") or (self.pos.get(sym) or {}).get("sector")}
            self.log_event("ORDER_CREATED", ref=oid, payload={
                "target_id": self.current_target["target_id"], "symbol": sym,
                "side": "buy" if delta > 0 else "sell", "qty": abs(delta),
                "urgency": "intraday", "reason": "target_reconcile",
                "ref_price": px,
                "valid_until": self.orders[oid]["valid_until"]})
        # 目标表外的持仓：目标持续生效 = 清仓差分也要持续。
        # （日线节奏下 _diff_orders 的 8h TTL 单会在下一根 bar 前过期，故在此补挂；
        #   盘中分钟 bar 下 _diff_orders 已即时成交，这里 pend 会挡住重复挂单。）
        tgt_syms = {t["symbol"] for t in self.current_target.get("targets", [])}
        for sym, p in list(self.pos.items()):
            if sym in tgt_syms or pend.get(sym, 0) < 0:
                continue
            if today and str((self.bars.get(sym) or {}).get("ts", ""))[:10] < today:
                continue  # 今日 bar 未到：不用昨收挂清仓单（跳空低开会卡追价带）
            px = self.last_price(sym) or p["last_price"]
            if not px:
                continue
            qty = int(p["avail"] / lot) * lot
            if qty <= 0:
                # 清仓尾差：不足一手的零股一并卖出（标的已不在目标里；
                # 否则零股永远清不掉——安澜 2026-12-12 缺陷报告的另一半）
                qty = int(p["avail"])
                if qty <= 0:
                    continue
            oid = "ord-" + uuid.uuid4().hex[:12]
            self.orders[oid] = {
                "order_id": oid, "target_id": self.current_target["target_id"],
                "symbol": sym, "side": "sell", "qty": qty, "filled": 0,
                "state": "open", "urgency": "intraday", "ref_price": px,
                "max_chase_pct": None,
                "valid_until": (self._now() + timedelta(hours=8)).isoformat(),
                "sector": p.get("sector")}
            self.log_event("ORDER_CREATED", ref=oid, payload={
                "target_id": self.current_target["target_id"], "symbol": sym,
                "side": "sell", "qty": qty, "urgency": "intraday",
                "reason": "target_absent_reconcile", "ref_price": px,
                "valid_until": self.orders[oid]["valid_until"]})

    # ---------------------------------------------------------- 撮合

    def _limit_prices(self, symbol):
        pc = self.prev_close.get(symbol)
        if not pc:
            return None, None
        lim = BOARD_LIMIT[board_of(symbol)]
        return round_price(pc * (1 - lim)), round_price(pc * (1 + lim))

    def _match_symbol(self, sym, bar, out):
        if bar.get("halted"):
            return
        limit_dn, limit_up = self._limit_prices(sym)
        for oid in list(self.orders):
            o = self.orders[oid]
            if o["symbol"] != sym:
                continue
            # v2：条件单（stop/cond）pending 待触发，触发当根转 open 并撮合
            if o["state"] == "pending":
                if not self._trigger_hit(o, bar):
                    continue
                o["state"] = "open"
                o["ref_price"] = bar["close"]
                # 触发后转 market 撮合（公示 §2.4）：追价带设 100% 使其不再约束，
                # 成交价 = bar close ± impact_cost（与市价单同一口径）
                o["max_chase_pct"] = 1.0
                self.log_event("ORDER_TRIGGERED", ref=oid, payload={
                    "order_id": oid, "symbol": sym, "side": o["side"],
                    "type": o.get("type", "market"), "trigger_price": bar["close"],
                    "ts": bar["ts"]})
            if o["state"] != "open":
                continue
            if o["urgency"] == "close_auction" and bar["ts"][11:16] < "14:57":
                continue
            # v2 限价单：买需 bar.low ≤ 限价，卖需 bar.high ≥ 限价
            lp = o.get("limit_price")
            if o.get("type") == "limit" and lp:
                if o["side"] == "buy" and bar["low"] > lp:
                    continue
                if o["side"] == "sell" and bar["high"] < lp:
                    continue
            locked = (o["side"] == "buy" and limit_up and bar["low"] >= limit_up) or \
                     (o["side"] == "sell" and limit_dn and bar["high"] <= limit_dn)
            if locked:
                if not o.get("queued_at"):
                    o["queued_at"] = bar["ts"]
                    self.log_event("ORDER_QUEUED", ref=oid,
                                   payload={"reason": "limit_locked", "ts": bar["ts"]})
                continue
            qty = self._fillable_qty(o, bar)
            if qty <= 0:
                continue
            px = self._fill_price(o, bar)
            if px is None:
                continue
            self._execute_fill(o, px, qty, bar, out)

    def _fillable_qty(self, o, bar):
        remain = o["qty"] - o["filled"]
        cap = int(bar["volume"] * self.cfg["volume_cap_pct"])
        lot = self.cfg["lot_size"]
        star_buy = board_of(o["symbol"]) == "star" and o["side"] == "buy"
        if star_buy and o["qty"] < self.cfg["star_min_lot"]:
            return 0
        if star_buy:
            # 科创板买入 >=200 后 1 股递增；bar 量上限也按 1 股，不能再 //100。
            return max(0, min(int(remain), cap))
        if o["side"] == "buy":
            remain = remain // lot * lot
        return max(0, min(remain, cap // lot * lot))

    def _fill_price(self, o, bar):
        # v2 限价单：成交价 = limit_price（公示 §2.4 口径，保守简单）
        if o.get("type") == "limit" and o.get("limit_price"):
            return o["limit_price"]
        chase_pct = o.get("max_chase_pct")
        if chase_pct is None:
            chase_pct = self.cfg["max_chase_pct_default"]
        if o["side"] == "buy":
            ask = round_price(bar["close"] * (1 + self.cfg["impact_cost"]))
            chase = round_price(o["ref_price"] * (1 + chase_pct))
            if ask > chase:
                return None
            return ask
        bid = round_price(bar["close"] * (1 - self.cfg["impact_cost"]))
        chase = round_price(o["ref_price"] * (1 - chase_pct))
        if bid < chase:
            return None
        return bid

    def _execute_fill(self, o, px, qty, bar, out):
        fee = self._fee(o["symbol"], o["side"], px, qty)
        if o["side"] == "buy":
            cost = px * qty + fee
            if cost > self.cash:
                # 现金裁剪也与申报尺一致：star 买单 1 股递增，其余按 lot。
                affordable = int(self.cash / (px * (1 + 0.001)))
                if board_of(o["symbol"]) == "star":
                    qty = min(o["qty"] - o["filled"], affordable)
                else:
                    qty = affordable // self.cfg["lot_size"] * self.cfg["lot_size"]
                if qty <= 0:
                    o["state"] = "expired"
                    self.log_event("ORDER_EXPIRED", ref=o["order_id"],
                                   payload={"reason": "insufficient_cash"})
                    return
                fee = self._fee(o["symbol"], o["side"], px, qty)
                cost = px * qty + fee
            self.cash -= cost
            p = self.pos.setdefault(o["symbol"], {
                "qty": 0, "avail": 0, "last_price": px, "sector": o.get("sector")})
            p["qty"] += qty
            p["last_price"] = px
            self.pending_t1[o["symbol"]] = self.pending_t1.get(o["symbol"], 0) + qty
        else:
            p = self.pos.get(o["symbol"])
            if not p or p["avail"] < qty:
                qty = (p["avail"] if p else 0) // self.cfg["lot_size"] * self.cfg["lot_size"]
                if qty <= 0:
                    o["state"] = "expired"
                    self.log_event("ORDER_EXPIRED", ref=o["order_id"],
                                   payload={"reason": "insufficient_avail"})
                    return
                fee = self._fee(o["symbol"], o["side"], px, qty)
            p["qty"] -= qty
            p["avail"] -= qty
            self.cash += px * qty - fee
            if p["qty"] == 0:
                del self.pos[o["symbol"]]
        o["filled"] += qty
        fully = o["filled"] >= o["qty"]
        o["state"] = "filled" if fully else "open"
        self.log_event("ORDER_FILLED" if fully else "ORDER_PART", ref=o["order_id"],
                       payload={"target_id": o["target_id"], "symbol": o["symbol"],
                                "side": o["side"], "price": px, "qty": qty,
                                "fee": round(fee, 2), "ts": bar["ts"],
                                "slippage_vs_bar_close": round(px / bar["close"] - 1, 5)})
        out["fills"] += 1
        self.publish_snapshot()

    def _fee(self, symbol, side, px, qty):
        amount = px * qty
        fee = max(amount * self.cfg["commission_rate"], self.cfg["commission_min"])
        if side == "sell":
            fee += amount * self.cfg["stamp_tax_rate"]
        if is_sh(symbol):
            fee += amount * self.cfg["transfer_fee_rate"]
        return fee

    def _star_minlot_stuck(self, o):
        """科创板买单 qty < star_min_lot：_fillable_qty 恒为 0，整段 TTL 不可成交（a1de mail#995）。
        只认 buy 侧——科创板卖出不足 200 股是允许的（零股/尾差卖出），_lot_delta 卖出侧已放行。"""
        return (o.get("side") == "buy" and o.get("state") in ("open", "pending")
                and board_of(o.get("symbol", "")) == "star"
                and int(o.get("qty") or 0) < int(self.cfg["star_min_lot"]))

    def _expire_orders(self, scope="day"):
        now_iso = self._now().isoformat()
        for oid in list(self.orders):
            o = self.orders[oid]
            if o["state"] not in ("open", "pending"):
                continue
            reason = scope
            if scope == "day":
                expired = True
            elif self._star_minlot_stuck(o):
                # 司衡 2026-12-31：结构性不可成交的科创小额买单不等 TTL，下一根 bar 直接作废；
                # 释放 pend 名额让 _reconcile_target 按 star_min_lot 同尺重算（修复后不再新挂）。
                expired, reason = True, "star_min_lot"
            elif o.get("urgency") == "close_auction":
                expired = False
            else:
                expired = bool(o.get("valid_until") and o["valid_until"] < now_iso)
            if expired:
                o["state"] = "expired"
                self.log_event("ORDER_EXPIRED", ref=oid,
                               payload={"reason": reason, "filled": o["filled"],
                                        "symbol": o.get("symbol"), "side": o.get("side"),
                                        "qty": o.get("qty")})

    # ---------------------------------------------------------- 目标权重（仓主契约）

    def _err(self, code, **kw):
        return {"ok": False, "error": code, **kw}

    def _target_fingerprint(self, targets):
        """靶指纹：[symbol, weight(round 6), sector, note?] 列表 sort_keys 后 md5。

        与影子提交器 decisions jsonl 的 targets_md5_canonical 同一算法（cross-check 可用）。
        v1.3.1：item 带 note 时 note 参与指纹（note 是靶身份的一部分）；
        不带 note 的靶指纹与旧算法逐位一致（旧调用方/影子 cross-check 不受影响）。
        放在实例方法上便于测试替身核对照。"""
        canon = json.dumps(sorted([{"symbol": str(t["symbol"]).lower(),
                                    "weight": round(float(t["weight"]), 6),
                                    "sector": str(t["sector"]) if t.get("sector") else None,
                                    **({"note": str(t["note"])} if t.get("note") else {})}
                                   for t in targets],
                                  key=lambda x: x["symbol"]),
                           sort_keys=True, ensure_ascii=False)
        return hashlib.md5(canon.encode("utf-8")).hexdigest()

    def submit_target(self, tgt: dict) -> dict:
        """仓主契约唯一写口。校验 → 受理 → 差分订单。拒单落 TARGET_REJECTED 事件。"""
        with self.lock:
            need = ("strategy_version", "targets", "reason")
            missing = [k for k in need if k not in tgt]
            if missing:
                return self._reject(tgt, "missing_fields", fields=missing)
            targets = tgt["targets"]
            if not isinstance(targets, list):
                return self._reject(tgt, "targets_must_be_list")
            if not isinstance(tgt["reason"], str) or len(tgt["reason"].strip()) < 4:
                return self._reject(tgt, "reason_required",
                                    note="一句话理由必填（≥4字符），让人看得懂为什么")
            if not isinstance(tgt.get("strategy_version"), str) or \
                    not tgt["strategy_version"].strip():
                return self._reject(tgt, "strategy_version_required")
            seen = set()
            declared = set()
            total = 0.0
            for t in targets:
                if not isinstance(t, dict) or "symbol" not in t or "weight" not in t:
                    return self._reject(tgt, "target_item_shape",
                                        note="每项需 {symbol, weight}")
                sym = str(t["symbol"]).lower()
                w = float(t["weight"])
                if sym in seen:
                    return self._reject(tgt, "duplicate_symbol", symbol=sym)
                seen.add(sym)
                if w < 0 or w > 1:
                    return self._reject(tgt, "weight_out_of_range", symbol=sym, weight=w)
                # v1.3.1：item 可选 note（字符串，≤2KB UTF-8）。原样持久、撮合忽略、
                # 不索引不检索；note 参与指纹——note-only 变化 = 新审计版本，
                # 不产生额外订单、不改执行语义、不被同日去重拒收。
                if t.get("note") is not None:
                    if not isinstance(t["note"], str):
                        return self._reject(tgt, "note_must_be_string", symbol=sym)
                    if len(t["note"].encode("utf-8")) > 2048:
                        return self._reject(tgt, "note_too_long", symbol=sym,
                                            bytes=len(t["note"].encode("utf-8")),
                                            limit=2048)
                # 可交易池：现持仓、见过价（bar），或本次申报 declare=true（登记进池）
                if w > 0 and sym not in self.pos and self.last_price(sym) is None:
                    if t.get("declare"):
                        declared.add(sym)
                        continue
                    return self._reject(
                        tgt, "symbol_not_tradeable", symbol=sym,
                        note="不在可交易池（未见过该标的行情）；可带 declare:true 申报登记，"
                             "行情到达后自动开始撮合")
                total += w
            if total > 1 - self.cfg["cash_floor"] + 1e-9:
                return self._reject(tgt, "target_exceeds_cash_floor",
                                    total=round(total, 4),
                                    cap=round(1 - self.cfg["cash_floor"], 4))
            cap = self.cfg["max_single_weight"]
            over = {t["symbol"]: t["weight"] for t in targets
                    if float(t["weight"]) > cap + 1e-12}
            if over:
                return self._reject(tgt, "single_weight_over_cap", over=over, cap=cap)
            sector_cap = self.cfg["sector_cap"]
            sectors = {}
            for t in targets:
                sec = (self.pos.get(str(t["symbol"]).lower(), {}) or {}).get("sector") \
                    or t.get("sector")
                if sec:
                    sectors[sec] = sectors.get(sec, 0) + float(t["weight"])
            bad = {s: round(w, 4) for s, w in sectors.items() if w > sector_cap + 1e-9}
            if bad:
                return self._reject(tgt, "sector_cap_breached", sectors=bad,
                                    cap=sector_cap)
            if self.frozen:
                return self._reject(tgt, "engine_frozen")
            # 总回撤冻结中 / 日亏熔断当日：不再整单拒绝。目标照常受理（意图留在账上，
            # 解冻后按现行目标对账执行），买单在 _diff_orders 里压掉——与
            # _reconcile_target 同一个 no_buys 表达式。此前只拦「空仓且权重>0」，
            # 已有持仓的标的加仓可绕过停新开仓（d7d0 报告 2026-12-12 观察 2）。

            # 受理
            # 同日同靶去重（v1.2.8，2026-12-14 提案公示；仅开启 dedupe_target_same_day 的实例生效）：
            # 同一自然日已受理过完全相同的靶 → 拒收 target_dupe_same_day，不重复受理。
            # 「自然日」用本提交的墙钟 ts（now_cn()），不用 self.trading_day——影子提交器 09:15
            # 京提交时上一根 bar 还是昨日 15:00，day-open（09:25 喂价后）才推进 trading_day，
            # 按 trading_day 判会把同日两发算成两天。「同靶」指纹 = targets 规范化 md5
            # （[symbol, weight(round 6), sector] 排序后 json——与影子提交器 decisions jsonl
            #  里 targets_md5_canonical 同一算法），sector 差异算不同靶（行业上限语义不同）。
            if self.cfg.get("dedupe_target_same_day"):
                fp_now = self._target_fingerprint(targets)
                dup = self.db.execute(
                    "SELECT ref,payload,ts FROM events WHERE type='TARGET_ACCEPTED' "
                    "ORDER BY id DESC LIMIT 500").fetchall()
                for row in dup:
                    row_day = str(row["ts"])[:10]
                    if row_day != now_cn().strftime("%Y-%m-%d"):
                        continue
                    p_acc = json.loads(row["payload"])
                    if p_acc.get("targets_fingerprint") == fp_now:
                        return self._reject(
                            tgt, "target_dupe_same_day",
                            dupe_of=p_acc.get("target_id"),
                            accepted_at=row["ts"],
                            note="同日已受理过完全相同的靶（防多写手双提交污染账本）；"
                                 "重投不同靶（改主意/纠错）不受影响，跨日不受影响")
            tid = "tgt-" + uuid.uuid4().hex[:12]
            ts = self._now().isoformat()
            for dsym in sorted(declared):
                self.log_event("SYMBOL_DECLARED", ref=dsym,
                               payload={"target_id": tid,
                                        "note": "仓主申报标的入池；行情到达后自动撮合"})
            # r9（估值 42a8 #2620 五）：record 保留提交件自报的 sector——否则订单/持仓的
            # sector 恒 None，/positions 读数恒空，规则 §4「按持仓 sector 字段」字面落空。
            # 兼容：旧提交件没带 sector 就与现状一致；持仓上没写过的（复牌前建仓）沿用旧值。
            record = {"target_id": tid, "strategy_version": tgt["strategy_version"],
                      "targets": [{"symbol": str(t["symbol"]).lower(),
                                   "weight": float(t["weight"]),
                                   **({"sector": str(t["sector"])} if t.get("sector") else {}),
                                   **({"note": t["note"]} if t.get("note") else {})}
                                  for t in targets],
                      "reason": tgt["reason"], "ts": ts}
            if self.cfg.get("dedupe_target_same_day"):
                record["targets_fingerprint"] = self._target_fingerprint(targets)
            self.db.execute(
                "INSERT INTO targets(target_id,ts,state,strategy_version,reason,payload) "
                "VALUES(?,?,?,?,?,?)",
                (tid, ts, "ACCEPTED", tgt["strategy_version"], tgt["reason"],
                 json.dumps(record, ensure_ascii=False)))
            self.db.commit()
            self.current_target = record
            # 已收盘日只受理目标，不生成必于当晚 TTL 过期的差分单（司衡 A23）。
            # 下一交易日首根 bar 的 _on_new_trading_day 先解冻 T+1，再由既有
            # _reconcile_target 按当时真实价格创建订单。TARGET_ACCEPTED 仍是权威
            # 目标事件，orders=[] + deferred_next_open 明示不是漏下单。
            defer_orders = bool(getattr(self, "_day_closed", None)
                                and self.trading_day == self._day_closed)
            if defer_orders:
                orders, suppressed = [], []
            else:
                orders, suppressed = self._diff_orders(record)
            self.log_event("TARGET_ACCEPTED", ref=tid, payload={
                "target_id": tid,
                "strategy_version": tgt["strategy_version"],
                "targets": record["targets"], "reason": tgt["reason"],
                "ts": ts, "orders": [o["order_id"] for o in orders],
                **({"targets_fingerprint": record["targets_fingerprint"]}
                   if record.get("targets_fingerprint") else {}),
                **({"deferred_next_open": True, "defer_reason": "closed_day_t1_rotation"}
                   if defer_orders else {}),
                "buys_suppressed": suppressed})
            self.publish_snapshot()
            resp = {"ok": True, "target_id": tid, "accepted_at": ts,
                    "orders": [o["order_id"] for o in orders],
                    "note": ("目标已受理；已收盘日不挂死单，下一交易日解冻后按实时价差分"
                             if defer_orders else "差分订单已挂出，随行情撮合；不提交即维持本目标")}
            if suppressed:
                resp["buys_suppressed"] = suppressed
                resp["note"] = ("目标已受理，但停新开仓中（总回撤冻结或日亏熔断当日）："
                                "买单不挂，解冻/次日按现行目标自动对账执行")
            return resp

    def _reject(self, tgt, code, **kw):
        did = (tgt or {}).get("target_id") or (tgt or {}).get("strategy_version") or "unknown"
        ts = self._now().isoformat()
        tid = "rej-" + uuid.uuid4().hex[:12]
        self.db.execute(
            "INSERT INTO targets(target_id,ts,state,strategy_version,reason,payload) "
            "VALUES(?,?,?,?,?,?)",
            (tid, ts, "REJECTED:" + code, str((tgt or {}).get("strategy_version")),
             str((tgt or {}).get("reason")), json.dumps(tgt or {}, ensure_ascii=False)))
        self.db.commit()
        self.log_event("TARGET_REJECTED", ref=tid,
                       payload={"error": code, "submitter_ref": did, **kw})
        return self._err(code, **kw)

    def _diff_orders(self, record):
        """订单 = 目标 − 当前 的差分。返回 (orders, suppressed_buys)。

        停新开仓（总回撤冻结中，或日亏熔断当日）：买单不挂、目标照常受理——
        与 _reconcile_target 同一个 no_buys 表达式（d7d0 报告 2026-12-12 观察 2：
        此前提交路径只拦「空仓新开」，已有持仓的标的加仓能绕过停新开仓）。
        """
        eq = self.equity()
        orders = []
        suppressed = []
        no_buys = self.opens_frozen or getattr(self, "_stop_loss_fired", False) or (
            getattr(self, "_circuit_fired_day", None) == self.trading_day)
        targets = {t["symbol"]: t for t in record["targets"]}
        lot = self.cfg["lot_size"]
        for sym, t in targets.items():
            cur = self.pos.get(sym, {}).get("qty", 0)
            px = self.last_price(sym)
            if not px:
                continue
            want_qty = int(round(t["weight"] * eq / px))
            delta = want_qty - cur
            if delta > 0 and no_buys:
                suppressed.append({"symbol": sym, "weight": t["weight"],
                                   "qty": abs(delta)})
                continue
            # 司衡 2026-12-31（a1de mail#858）：减仓侧受 T+1 可卖量约束（与 _reconcile_target 同一把尺）。
            # 当日锁定仓导致的未达目标是合法状态，不挂必然 insufficient_avail 的卖单。
            if delta < 0:
                sellable = self.pos.get(sym, {}).get("avail", 0) - self._open_sell_qty(sym)
                if sellable <= 0:
                    continue          # T+1 锁定仓：合法未达，不挂必然失败的卖单
                delta = max(delta, -sellable)
            # 对账阈值（v1.2.7 修）：提交路径与持续对账路径同一把尺子——已有持仓、差分价值
            # 小于目标市值 × tol_pct 的不动。此前这里不读 tol_pct：回测只在决策日提交目标，
            # 阈值在回测里等于没有，实盘却每分钟生效（同一组参数两种行为）。
            # 清仓方向（目标量 0）不受阈值拦：退出就是退出。
            if want_qty > 0 and self._tol_skipped(cur, delta, px, float(t["weight"]), eq):
                continue
            # 整手规则买卖统一（安澜 2026-12-12）：零股微卖不挂；清仓（目标量 0）才允许零股
            raw = delta
            delta = self._lot_delta(sym, delta, cur=cur, full_exit=(want_qty <= 0))
            if delta == 0:
                continue
            if delta > 0 and delta != raw:
                target_qty = want_qty
                self.log_event("ORDER_QTY_ADJUSTED", ref=sym,
                               payload={"target_id": record["target_id"],
                                        "symbol": sym, "side": "buy",
                                        "requested_qty": raw,
                                        "adjusted_qty": delta,
                                        "lot_size": lot, "price": px,
                                        "target_qty": target_qty,
                                        "reason": "odd_lot_buy"})
            oid = "ord-" + uuid.uuid4().hex[:12]
            o = {"order_id": oid, "target_id": record["target_id"],
                 "symbol": sym, "side": "buy" if delta > 0 else "sell",
                 "qty": abs(delta), "filled": 0, "state": "open",
                 "urgency": "intraday",
                 "ref_price": px, "max_chase_pct": None,
                 "valid_until": (self._now() + timedelta(hours=8)).isoformat(),
                 "sector": t.get("sector") or (self.pos.get(sym) or {}).get("sector")}
            self.orders[oid] = o
            self.log_event("ORDER_CREATED", ref=oid, payload={
                "target_id": record["target_id"], "symbol": sym, "side": o["side"],
                "qty": o["qty"], "urgency": o["urgency"],
                "valid_until": o["valid_until"]})
            orders.append(o)
        # 目标表里没有的现有持仓 = 清仓差分
        for sym, p in self.pos.items():
            if sym in targets:
                continue
            px = self.last_price(sym) or p["last_price"]
            # 司衡 2026-12-31（a1de mail#858）：目标外清仓同样受 T+1 可卖量约束（当日买入的锁定部分
            # 次日解冻后由 _reconcile_target 的 target_absent_reconcile 持续清）。
            sellable = p.get("avail", 0) - self._open_sell_qty(sym)
            if sellable <= 0:
                continue
            delta = -int(sellable / lot) * lot if sellable >= lot else -sellable
            if delta == 0:
                continue
            oid = "ord-" + uuid.uuid4().hex[:12]
            o = {"order_id": oid, "target_id": record["target_id"], "symbol": sym,
                 "side": "sell", "qty": abs(delta), "filled": 0, "state": "open",
                 "urgency": "intraday", "ref_price": px, "max_chase_pct": None,
                 "valid_until": (self._now() + timedelta(hours=8)).isoformat(),
                 "sector": p.get("sector")}
            self.orders[oid] = o
            self.log_event("ORDER_CREATED", ref=oid, payload={
                "target_id": record["target_id"], "symbol": sym, "side": "sell",
                "qty": o["qty"], "urgency": "intraday", "reason": "target_absent"})
            orders.append(o)
        return orders, suppressed

    # ---------------------------------------------------------- v2 订单接口（arena-engine/2）
    # 设计（2026-12-22，42a8 × c183 协商，待 admin 批准 v1.3.0-draft 后部署）：
    # - 写口 POST /orders：单标的订单，client_order_id 幂等；type = market|limit|stop|cond。
    # - 状态机：pending（stop/cond 未触发）→ open（工作）→ filled / canceled / expired。
    #   与 v1 兼容：v1 差分单只有 open/filled/expired，无 pending。
    #   命名对齐公示 v1.3.0-draft（c183 harness 同口径）：canceled（单 L）、
    #   ORDER_ACCEPTED/PART/FILLED/CANCELED/EXPIRED/TRIGGERED、RISK_BLOCKED、
    #   STRATEGY_STOP、KILL_SWITCH；风控=notional pct/权重/现金下限/板限价格带。
    # - 撮合复用现有 bar 原语（板限/整手/费用/公司行动/追价带），限价单以 limit_price 封顶。
    # - 事件映射（对公示）：ACCEPTED→ORDER_ACCEPTED（v2 直投）/ORDER_CREATED（v1 差分）；
    #   PARTIAL→ORDER_PART；FILL→ORDER_FILLED；CANCEL→ORDER_CANCELED；EXPIRE→ORDER_EXPIRED；
    #   REJECT/RISK_BLOCK→TARGET_REJECTED（v1）/RISK_BLOCKED（v2）；触发→ORDER_TRIGGERED。
    # - 风控前置：max_order_notional / 单标的权重上限 / 现金 / 可卖量 / 止损冻结；全部拒单留痕。
    # - kill switch：POST /admin/kill = 全冻结 + 撤全部挂单。

    def submit_order(self, body: dict) -> dict:
        """单标的订单写口（v2）。幂等（client_order_id）+ 预交易风控。"""
        with self.lock:
            if not self.cfg.get("orders_v2"):
                return self._err("orders_v2_disabled")
            need = ("symbol", "side", "type", "strategy_version", "reason",
                    "client_order_id")
            missing = [k for k in need if k not in body or body[k] in (None, "")]
            if missing:
                return self._err("missing_fields", fields=missing)
            sym = str(body["symbol"]).lower()
            side = str(body["side"]).lower()
            otype = str(body["type"]).lower()
            if side not in ("buy", "sell"):
                return self._err("bad_side", side=side)
            if otype not in ("market", "limit", "stop", "cond"):
                return self._err("bad_type", type=otype)
            # v1.3.1：可选 source ∈ {manual, auto}，缺省 manual。
            # 非法值 → source_not_allowed，零订单零事件；ORDER_ACCEPTED 原样记录
            # 请求所报 source（不按 client_order_id 前缀派生，不默认覆盖）。
            source = body.get("source", "manual")
            if source is None:
                source = "manual"
            if not isinstance(source, str) or source not in ("manual", "auto"):
                return self._err("source_not_allowed", source=source,
                                 allowed=["manual", "auto"])
            if not isinstance(body.get("reason"), str) or len(body["reason"].strip()) < 4:
                return self._err("reason_required")
            coid = str(body["client_order_id"])
            # 幂等：同 client_order_id 返回原单，不产生新事件、不产生新订单
            row = self.db.execute(
                "SELECT order_id FROM client_orders WHERE client_order_id=?",
                (coid,)).fetchone()
            if row:
                oid = row["order_id"]
                o = self.orders.get(oid)
                return {"ok": True, "order_id": oid, "duplicate": True,
                        "state": (o or {}).get("state", "archived"),
                        "note": "重复 client_order_id：返回原单，未重复下单"}
            # 数量：qty 或 weight（按最新价折算）
            qty = body.get("qty")
            if qty is None and body.get("weight") is not None:
                px0 = self.last_price(sym)
                if not px0:
                    return self._err("no_price_for_weight", symbol=sym)
                qty = int(round(float(body["weight"]) * self.equity() / px0))
            if qty is None:
                return self._err("qty_or_weight_required")
            qty = int(qty)
            lot = self.cfg["lot_size"]
            if qty < lot or qty % lot != 0:
                return self._err("qty_must_be_lot_multiple", qty=qty, lot=lot)
            # 可交易池（与 /target 同口径）
            if sym not in self.pos and self.last_price(sym) is None:
                return self._err("symbol_not_tradeable", symbol=sym,
                                 note="不在可交易池（未见过该标的行情）")
            if self.frozen:
                return self._err("engine_frozen")
            # ---- 预交易风控 ----
            px = self.last_price(sym) or 0
            notional = qty * px
            # 板限价格带（公示 §3）：limit_price / stop_price 须在当日涨跌停带内，
            # 属于风控前置检查（受理前拒，落 RISK_BLOCKED；而非受理后拒绝）
            dn, up = self._limit_prices(sym)
            if otype == "limit" and float(body.get("limit_price") or 0) <= 0:
                return self._err("limit_price_required")
            if otype == "stop" and float(body.get("stop_price") or 0) <= 0:
                return self._err("stop_price_required")
            if otype == "cond":
                c = body.get("cond") or {}
                if "price_above" not in c and "price_below" not in c:
                    return self._err("cond_requires_price_above_or_below")
            chk = ({"limit_price": float(body.get("limit_price") or 0)}
                   if otype == "limit" else
                   {"stop_price": float(body.get("stop_price") or 0)}
                   if otype == "stop" else None)
            if chk and dn:
                pv = round_price(chk[list(chk)[0]])
                if pv <= 0 or not (dn <= pv <= up):
                    self.log_event("RISK_BLOCKED", ref=coid, payload={
                        "symbol": sym, "side": side, "qty": qty,
                        "kind": "order_price_out_of_band", "price": pv,
                        "band": [dn, up], "ts": self._now().isoformat()})
                    return self._err("order_price_out_of_band", price=pv,
                                     band=[dn, up],
                                     note="限价/止损价须在当日涨跌停带内")
            mon = float(self.cfg.get("max_order_notional") or 0)
            mon_pct = float(self.cfg.get("max_order_notional_pct") or 0)
            cap_pct = mon_pct * self.equity() if mon_pct > 0 else None
            cap = min([c for c in (mon, cap_pct) if c] or [0])
            if cap > 0 and notional > cap:
                self.log_event("RISK_BLOCKED", ref=coid, payload={
                    "symbol": sym, "side": side, "qty": qty,
                    "notional": round(notional, 2),
                    "cap": round(cap, 2), "cap_abs": mon,
                    "cap_pct": mon_pct, "reason": "max_order_notional",
                    "ts": self._now().isoformat()})
                return self._err("max_order_notional_exceeded",
                                 notional=round(notional, 2), cap=round(cap, 2))
            if side == "buy":
                # 状态门优先：停新开仓（策略止损/总回撤）中的买单无论大小一律拒
                if self._stop_loss_fired or self.opens_frozen:
                    return self._err("buys_frozen",
                                     reason="stop_loss" if self._stop_loss_fired
                                     else "opens_frozen")
                est_cost = notional * (1 + self.cfg["commission_rate"]) + \
                    self.cfg["commission_min"]
                if est_cost > self.cash:
                    return self._err("insufficient_cash",
                                     est_cost=round(est_cost, 2),
                                     cash=round(self.cash, 2))
                floor = float(self.cfg.get("cash_floor") or 0)
                if floor > 0 and self.cash - est_cost < floor * self.equity():
                    return self._err("cash_floor_breach",
                                     cash_after=round(self.cash - est_cost, 2),
                                     floor=round(floor * self.equity(), 2))
                w_after = (self.pos.get(sym, {}).get("qty", 0) * px + notional) \
                    / max(self.equity(), 1)
                if w_after > self.cfg["max_single_weight"] + 1e-9:
                    return self._err("single_weight_over_cap",
                                     weight_after=round(w_after, 4),
                                     cap=self.cfg["max_single_weight"])
            if side == "sell":
                p = self.pos.get(sym)
                if not p or p["avail"] < qty:
                    return self._err("insufficient_avail", symbol=sym,
                                     avail=(p or {}).get("avail", 0), qty=qty)
            # ---- 受理 ----
            oid = "ord-" + uuid.uuid4().hex[:12]
            ts = self._now().isoformat()
            state = "pending" if otype in ("stop", "cond") else "open"
            o = {"order_id": oid, "target_id": "direct",
                 "symbol": sym, "side": side, "qty": qty, "filled": 0,
                 "state": state, "urgency": "intraday", "ref_price": px,
                 "max_chase_pct": None,
                 "valid_until": self._v2_valid_until(),
                 "sector": (self.pos.get(sym) or {}).get("sector"),
                 "type": otype, "client_order_id": coid,
                 "source": source,
                 "strategy_version": body["strategy_version"],
                 "reason": body["reason"]}
            if otype == "limit":
                o["limit_price"] = round_price(float(body.get("limit_price") or 0))
            if otype == "stop":
                o["stop_price"] = round_price(float(body.get("stop_price") or 0))
            if otype == "cond":
                c = body.get("cond") or {}
                o["cond"] = ({"price_above": float(c["price_above"])}
                             if "price_above" in c
                             else {"price_below": float(c["price_below"])})
            if body.get("expire_ts"):
                o["valid_until"] = str(body["expire_ts"])
            if body.get("max_chase_pct") is not None:
                o["max_chase_pct"] = float(body["max_chase_pct"])
            self.orders[oid] = o
            self.db.execute(
                "INSERT INTO client_orders(client_order_id, order_id, ts) VALUES(?,?,?)",
                (coid, oid, ts))
            self.db.commit()
            self.log_event("ORDER_ACCEPTED", ref=oid, payload={
                "order_id": oid, "client_order_id": coid, "symbol": sym,
                "side": side, "type": otype, "qty": qty, "state": state,
                "source": source,
                "strategy_version": body["strategy_version"],
                "reason": body["reason"], "ts": ts,
                **({"limit_price": o["limit_price"]} if otype == "limit" else {}),
                **({"stop_price": o["stop_price"]} if otype == "stop" else {}),
                **({"cond": o["cond"]} if otype == "cond" else {})})
            self.publish_snapshot()
            return {"ok": True, "order_id": oid, "state": state,
                    "note": "订单已受理" + ("；等待触发" if state == "pending"
                                           else "；等待撮合")}

    def _v2_valid_until(self) -> str:
        """v2 订单默认有效期：当日 15:00 前提交 → 当日 15:00 收盘；
        15:00 后提交 → 次日 15:00 收盘（覆盖下一整节交易时段）。
        背景：v1 差分单 8h TTL 靠每根 bar 重挂自愈；v2 直投单无重挂，
        8h TTL 会在下一根 bar（次日 09:30/15:00）到达前过期。"""
        now = self._now()
        if now.hour * 60 + now.minute < 15 * 60:
            end = now.replace(hour=15, minute=0, second=0, microsecond=0)
        else:
            end = (now + timedelta(days=1)).replace(
                hour=15, minute=0, second=0, microsecond=0)
        return end.isoformat()

    def cancel_order(self, order_id=None, client_order_id=None, reason="owner_cancel") -> dict:
        """撤单：open/pending 可撤；终态单拒撤。

        reason 默认 owner_cancel；平台清理已退市账本残留挂单时传 signal_retired（a1de mail#2002 提示4），
        事件 payload 原样留痕，不改订单身份。
        """
        with self.lock:
            if not order_id and client_order_id:
                row = self.db.execute(
                    "SELECT order_id FROM client_orders WHERE client_order_id=?",
                    (str(client_order_id),)).fetchone()
                if not row:
                    return self._err("order_not_found",
                                     client_order_id=client_order_id)
                order_id = row["order_id"]
            o = self.orders.get(order_id)
            if not o:
                return self._err("order_not_found", order_id=order_id)
            if o["state"] not in ("open", "pending"):
                return self._err("order_not_cancellable", order_id=order_id,
                                 state=o["state"])
            o["state"] = "canceled"
            self.log_event("ORDER_CANCELED", ref=order_id, payload={
                "order_id": order_id, "symbol": o["symbol"], "side": o["side"],
                "filled": o["filled"], "reason": str(reason or "owner_cancel"),
                "ts": self._now().isoformat()})
            self.publish_snapshot()
            return {"ok": True, "order_id": order_id, "state": "canceled"}

    def orders_view(self, state=None, symbol=None) -> dict:
        """GET /orders：订单状态查询（state=all|open|pending|filled|canceled|expired）。"""
        rows = []
        for o in self.orders.values():
            if state and state != "all" and o["state"] != state:
                continue
            if symbol and o["symbol"] != str(symbol).lower():
                continue
            rows.append({k: o.get(k) for k in (
                "order_id", "client_order_id", "symbol", "side", "type", "qty",
                "filled", "state", "source", "limit_price", "stop_price", "cond",
                "strategy_version", "reason", "valid_until")})
        return {"ok": True, "count": len(rows), "orders": rows}

    def attribution_view(self):
        """派生归因视图（v1.3.1，非权威、可重算、可丢弃）。

        从事件链（events-only）重算 {symbol: {opened_by, managed_by}}：
        opened_by  = 该票首笔买单成交所属 target_id（开仓来源）；
        managed_by = 最近一次含该票且 weight>0 的 TARGET_ACCEPTED 的 target_id。
        非第二事实源：不持久、无写口、可随时重算；丢了就从事件链再算。"""
        out = {}
        rows = self.db.execute(
            "SELECT type,ref,payload FROM events WHERE type IN "
            "('ORDER_FILLED','TARGET_ACCEPTED') ORDER BY id").fetchall()
        for r in rows:
            p = json.loads(r["payload"])
            if r["type"] == "ORDER_FILLED" and p.get("side") == "buy" \
                    and p.get("symbol"):
                d = out.setdefault(p["symbol"], {})
                d.setdefault("opened_by", p.get("target_id"))
            elif r["type"] == "TARGET_ACCEPTED":
                for t in p.get("targets") or []:
                    if float(t.get("weight") or 0) > 0 and t.get("symbol"):
                        out.setdefault(t["symbol"], {})["managed_by"] = \
                            p.get("target_id")
        return {"ok": True, "authoritative": False, "recomputable": True,
                "note": "派生视图：从事件链重算，可丢弃可重算；非第二事实源",
                "attribution": out}

    def _trigger_hit(self, o, bar) -> bool:
        """v2 条件触发：stop 看 stop_price 对 bar high/low；cond 看 price_above/below 对 bar close。"""
        t = o.get("type")
        if t == "stop":
            sp = o.get("stop_price")
            if o["side"] == "buy":
                return bar["high"] >= sp
            return bar["low"] <= sp
        if t == "cond":
            c = o.get("cond") or {}
            if "price_above" in c and bar["close"] >= c["price_above"]:
                return True
            if "price_below" in c and bar["close"] <= c["price_below"]:
                return True
        return False

    def _check_stop_loss(self):
        """v2 策略级止损：自 high_water 回撤达 stop_loss_pct → 停新开仓 + STRATEGY_STOP 事件。
        一次性触发；resume 清除。与总回撤熔断（opens_frozen）并存不冲突。"""
        sp = float(self.cfg.get("stop_loss_pct") or 0)
        if sp <= 0 or self.high_water <= 0:
            return
        if getattr(self, "_stop_loss_fired", False):
            return
        dd = self.equity() / self.high_water - 1
        if dd <= -sp:
            self._stop_loss_fired = True
            self._freeze_add("opens_frozen", "stop_loss")
            self._opens_frozen_day_index = self.day_index
            self.log_event("STRATEGY_STOP", ref="pod", payload={
                "drawdown": round(dd, 4), "threshold": -sp,
                "equity": round(self.equity(), 2),
                "high_water": round(self.high_water, 2),
                "day_index": self.day_index,
                "action": "new_opens_frozen",
                "ts": self._now().isoformat()})

    def kill(self, reason="admin") -> dict:
        """v2 kill switch：全冻结 + 撤全部挂单（open/pending → canceled）。"""
        with self.lock:
            self._freeze_add("frozen", "admin")
            n = 0
            for o in self.orders.values():
                if o["state"] in ("open", "pending"):
                    o["state"] = "canceled"
                    n += 1
                    self.log_event("ORDER_CANCELED", ref=o["order_id"],
                                   payload={"order_id": o["order_id"],
                                            "reason": "kill_switch",
                                            "ts": self._now().isoformat()})
            self.log_event("KILL_SWITCH", ref="all", payload={
                "reason": reason, "canceled_orders": n,
                "ts": self._now().isoformat()})
            return {"ok": True, "frozen": True, "canceled_orders": n}

    # ---------------------------------------------------------- 熔断与冻结

    def apply_flow(self, delta, reason="", flow_id="", flow_cost=None):
        """资金流转（规则 §6.1 / §6.1 v1.2）：调整本仓现金并落 CAPITAL_FLOW 事件。
        flow_cost（可选，>=0）：本笔抽资关联的机制性流转成本（费用+冲击，归因标记，单位元）。
          注意：成本在减仓卖单撮合成交时已从现金实扣，此处只记归因字段、**不再二次扣现金**。
          业绩口径剔除：r_t = (eq_t - delta + flow_cost)/eq_{t-1} - 1（缺省 0，兼容旧调用）。

        注资/撤资不是盈亏：同步抬高 high_water 与 day_ref_equity，
        避免注资被当成浮盈、撤资被当成回撤/日亏。
        """
        with self.lock:
            try:
                delta = float(delta)
            except Exception:
                return self._err("bad_delta", note="delta 必须是数字")
            if delta != delta or delta in (float("inf"), float("-inf")):
                return self._err("bad_delta", note="delta 非法")
            # 2026-12-28（e8d9 #e8d9-1 P1-2 / P0-1）：
            # ① flow_id 非空时按本仓查重（幂等，重复 POST 同 flow_id 只记一次，不重复加钱）；
            # ② 抽资不得造成负现金（引擎不擅自卖仓主持仓；现金不足则拒绝并提示先减持仓备现金）。
            if flow_id:
                dup = self.db.execute(
                    "SELECT 1 FROM events WHERE type='CAPITAL_FLOW' AND ref=? LIMIT 1",
                    (flow_id,)).fetchone()
                if dup:
                    return {"ok": True, "flow_id": flow_id, "duplicate": True,
                            "delta": 0.0, "cash": round(self.cash, 2),
                            "equity": round(self.equity(), 2),
                            "note": "同 flow_id 已落账（幂等跳过），未重复加减现金"}
            fc = 0.0
            if flow_cost is not None:
                try:
                    fc = float(flow_cost)
                except Exception:
                    return self._err("bad_flow_cost", note="flow_cost 必须是数字")
                if fc != fc or fc in (float("inf"), float("-inf")) or fc < 0:
                    return self._err("bad_flow_cost", note="flow_cost 非法（须为非负有限数）")
            before = self.cash
            if before + delta < 0.0:
                return self._err("insufficient_cash_for_flow",
                                 cash=round(before, 2), delta=delta,
                                 shortfall=round(-(before + delta), 2),
                                 note="抽资后现金将为负（引擎不擅自平仓）；请先减持仓备足现金或改资金分配方案")
            self.cash += delta
            eq = self.equity()
            # 注资/撤资不是盈亏：基期与 high_water 同步加上 delta（撤资也下调 high_water，避免历史高点虚高）
            self.high_water = max(0.0, self.high_water + delta)
            self.high_water = max(self.high_water, eq)
            self.day_ref_equity = eq
            self.log_event("CAPITAL_FLOW", ref=flow_id or None, payload={
                "delta": delta, "reason": reason, "cash_before": before,
                "cash_after": self.cash, "equity_after": eq,
                "flow_cost": fc,
                "ts": self._now().isoformat()})
            self._persist_projection()
            self.publish_snapshot()
            return {"ok": True, "flow_id": flow_id, "delta": delta,
                    "cash": round(self.cash, 2), "equity": round(eq, 2)}

    def apply_action(self, symbol, share_mult=1.0, cash_div=0.0, note="", ts=None, date=""):
        """公司行动（除权除息）：按除权因子调整持股与现金（2026-12-12 d7d0 观察 6 / e8d9）。

        行情源给的是**未复权 raw 价**：除权除息日若不调持股，送转/折算会让权益凭空
        腰斩或翻倍、分红会让持有人白丢股息，还会误触熔断。
          - share_mult：持股数量乘数（送股/转增/份额折算/合并）；1.0 = 无
          - cash_div：  每股现金分红（税前，元），按行动前股数记现金
        行动前撤掉该标的未成交挂单（旧单的价格基准已失效）。
        幂等：(symbol, date) 只应用一次（同一根 bar 的 open/close 两次喂入不重复）。
        """
        with self.lock:
            key = (symbol, date)
            if date and key in getattr(self, "_actions_applied", set()):
                return {"ok": True, "skipped": True, "reason": "already_applied"}
            p = self.pos.get(symbol)
            qty_before = p["qty"] if p else 0
            cash_before = self.cash
            mult = share_mult
            rights_frac = 1.0
            # 配股（e8d9 2026-12-12 报告）：cash_div < 0 = 每股老股的认购款（负数）。
            # 按认购处理（除权参考价口径下价值连续）；**现金不够就只认购付得起的部分**，
            # 不许把现金打成负数；认购不足的部分视为放弃。
            if p and qty_before and cash_div < 0 and abs(share_mult - 1.0) > 1e-12:
                cost = qty_before * (-cash_div)
                if cost > self.cash:
                    rights_frac = max(0.0, self.cash / cost) if cost > 0 else 0.0
                    mult = 1.0 + (share_mult - 1.0) * rights_frac
            if p and abs(mult - 1.0) > 1e-12:
                p["qty"] = int(round(p["qty"] * mult))
                p["avail"] = min(int(round(p["avail"] * mult)), p["qty"])
                if symbol in self.pending_t1:
                    self.pending_t1[symbol] = int(round(self.pending_t1[symbol] * mult))
                if p["qty"] <= 0:
                    del self.pos[symbol]
                    p = None
            if qty_before and cash_div:
                self.cash += qty_before * cash_div * (rights_frac if cash_div < 0 else 1.0)
            canceled = []
            for oid in list(self.orders):
                o = self.orders[oid]
                if o["symbol"] == symbol and o["state"] == "open":
                    o["state"] = "expired"
                    canceled.append(oid)
                    self.log_event("ORDER_EXPIRED", ref=oid,
                                   payload={"reason": "corporate_action", "date": date})
            if date:
                self._actions_applied.add(key)
            qty_after = self.pos.get(symbol, {}).get("qty", 0) if p else 0
            self.log_event("CORPORATE_ACTION", ref=symbol, payload={
                "date": date, "share_mult": share_mult, "cash_div": cash_div,
                "share_mult_effective": mult, "rights_subscription": rights_frac,
                "qty_before": qty_before, "qty_after": qty_after,
                "cash_before": round(cash_before, 2), "cash_after": round(self.cash, 2),
                "canceled_orders": canceled, "note": note,
                "ts": ts or self._now().isoformat()})
            self._persist_projection()
            return {"ok": True, "symbol": symbol, "date": date,
                    "share_mult": share_mult, "cash_div": cash_div,
                    "qty_before": qty_before, "qty_after": qty_after}

    def _breakers_exempt(self):
        """本仓是否豁免熔断（规则 v1.2.7）：仅基准仓（pod.kind == bench）且开关开。
        豁免的是**自动**熔断（日亏强减、总回撤停新开）；admin freeze/resume 不受影响。"""
        return (bool(self.cfg.get("bench_exempt_breakers"))
                and str((self.cfg.get("pod") or {}).get("kind") or "") == "bench")

    def _check_breakers(self):
        eq = self.equity()
        if eq > self.high_water:
            self.high_water = eq
        r = None
        if self._breakers_exempt():
            # 基准仓不熔断：若带着历史冻结状态（豁免前触发的），此处一并放行
            if "circuit" in self._opens_frozen_src:
                self._freeze_release("opens_frozen", "circuit")
                self.log_event("CIRCUIT_RESET", ref="total-dd", payload={
                    "equity": round(eq, 2), "high_water": round(self.high_water, 2),
                    "day_index": self.day_index, "action": "new_opens_resumed",
                    "release_reason": "bench_exempt"})
                r = "total_drawdown_release"
            return r
        if "circuit" not in self._opens_frozen_src and self.high_water > 0 and \
                eq / self.high_water - 1 < -self.cfg["total_drawdown_breaker"]:
            self._freeze_add("opens_frozen", "circuit")
            self._opens_frozen_day_index = self.day_index
            r = "total_drawdown"
            self.log_event("CIRCUIT_TRIGGERED", ref="total-dd", payload={
                "equity": round(eq, 2), "high_water": round(self.high_water, 2),
                "day_index": self.day_index,
                "freeze_days": self.cfg.get("total_drawdown_freeze_days", 20),
                "action": "new_opens_frozen"})
        elif "circuit" in self._opens_frozen_src:
            dd_ok = self.high_water > 0 and \
                eq / self.high_water - 1 >= -self.cfg.get("total_drawdown_release", 0.12)
            since = getattr(self, "_opens_frozen_day_index", None)
            days_ok = since is not None and \
                self.day_index - since >= self.cfg.get("total_drawdown_freeze_days", 20)
            if dd_ok or days_ok:
                # 滞回/时限解冻（只释放 circuit 来源，不动 admin/transfer 来源）
                hw_before = self.high_water
                if days_ok and not dd_ok:
                    # 时限解冻：回撤基准同步重置，否则下一根 bar 立刻重触发
                    self.high_water = eq
                self._freeze_release("opens_frozen", "circuit")
                r = "total_drawdown_release"
                self.log_event("CIRCUIT_RESET", ref="total-dd", payload={
                    "equity": round(eq, 2), "high_water": round(self.high_water, 2),
                    "high_water_before": round(hw_before, 2),
                    "day_index": self.day_index,
                    "action": "new_opens_resumed",
                    "release_reason": "drawdown_recovered" if dd_ok else "freeze_days_elapsed"})
        if self.day_ref_equity > 0 and \
                eq / self.day_ref_equity - 1 < -self.cfg["daily_loss_breaker"] \
                and not getattr(self, "_circuit_fired_day", None) == self.trading_day:
            self._circuit_fired_day = self.trading_day
            self._force_reduce()
            r = "daily_loss"
        return r

    def _force_reduce(self):
        floor = self.cfg["panic_position_floor"]
        eq = self.equity()
        target_value = eq * floor
        cur_value = eq - self.cash
        if cur_value <= target_value:
            return
        ratio = 1 - (cur_value - target_value) / cur_value
        dec_id = "circuit-" + self._now().strftime("%Y%m%d-%H%M%S")
        n = 0
        for sym, p in list(self.pos.items()):
            px = self.last_price(sym) or p["last_price"]
            sell = int(p["avail"] * ratio / self.cfg["lot_size"]) * self.cfg["lot_size"]
            if sell <= 0:
                continue
            oid = "ord-" + uuid.uuid4().hex[:12]
            self.orders[oid] = {
                "order_id": oid, "target_id": dec_id, "symbol": sym, "side": "sell",
                "qty": sell, "filled": 0, "state": "open", "urgency": "intraday",
                "ref_price": px, "max_chase_pct": None,
                "valid_until": (self._now() + timedelta(minutes=30)).isoformat(),
                "sector": p.get("sector")}
            self.log_event("ORDER_CREATED", ref=oid, payload={
                "target_id": dec_id, "symbol": sym, "side": "sell", "qty": sell,
                "urgency": "intraday", "reason": "circuit_force_reduce"})
            n += 1
        self.log_event("CIRCUIT_TRIGGERED", ref=dec_id, payload={
            "day_ref_equity": round(self.day_ref_equity, 2),
            "equity": round(eq, 2), "reduce_ratio": round(ratio, 3),
            "orders": n, "note": "免签章·规则先行·事后审计"})

    # ---------------------------------------------------------- 席位换绑（联赛 v1）
    def seat_transfer(self, body) -> dict:
        """原样过户（P0-3 修订版）：确定性 transfer_id + 幂等闸 + 回滚校验。"""
        with self.lock:
            ts = body.get("ts") or now_cn().isoformat()
            seat = body.get("seat")
            from_strategy = str(body.get("from_strategy") or "")
            to_strategy = str(body.get("to_strategy") or "")
            if not seat or not from_strategy or not to_strategy:
                return {"ok": False, "error": "missing_seat_or_strategy"}
            transfer_id = body.get("transfer_id")
            if not transfer_id:
                return {"ok": False, "error": "transfer_id_required"}
            rollback_of = body.get("rollback_of")
            # 幂等闸：同 transfer_id 已存在 → 返回已有结果，不重复落事件
            dup = self.db.execute(
                "SELECT payload FROM events WHERE type='SEAT_TRANSFER' AND ref=?",
                (transfer_id,)).fetchone()
            if dup:
                return {"ok": True, "transfer_id": transfer_id, "duplicate": True}
            eq = self.equity()
            positions = []
            for sym, p in sorted(self.pos.items()):
                px = self.last_price(sym) or p["last_price"]
                positions.append({"symbol": sym, "qty": p["qty"], "avail": p.get("avail", 0),
                                  "last": round(px, 4),
                                  "market_value": round(p["qty"] * px, 2)})
            payload = {
                "transfer_id": transfer_id,
                "seat": seat, "port": body.get("port"),
                "from_strategy": from_strategy, "from_agent": body.get("from_agent", ""),
                "to_strategy": to_strategy, "to_agent": body.get("to_agent", ""),
                "positions": positions,
                "cash": round(self.cash, 2),
                "nav": round(eq, 2),
                "ts": ts,
                "params_version": body.get("params_version", "v1"),
                "rollback_of": rollback_of,
                "note": body.get("note", "周赛换绑"),
            }
            if rollback_of:
                # 校验 1：rollback_of 必须指向已存在的正向事件
                fwd = self.db.execute(
                    "SELECT payload FROM events WHERE type='SEAT_TRANSFER' AND ref=?",
                    (rollback_of,)).fetchone()
                if not fwd:
                    return {"ok": False, "error": "rollback_of_not_found"}
                fpl = json.loads(fwd["payload"])
                if fpl.get("rollback_of"):
                    return {"ok": False, "error": "rollback_of_not_forward"}
                # 校验 2：同一 rollback_of 二次回滚拒（_seat_prev_target 已 None）
                if not self._seat_prev_target:
                    return {"ok": False, "error": "no_prev_target"}
                # B 方案：不再写 frozen_after/opens_frozen_after；回滚只释放正向 tid 的 transfer 来源
                payload["prev_high_water"] = body.get("prev_high_water")
                payload["day_ref_equity"] = body.get("day_ref_equity")
                prev = self._seat_prev_target
                self.current_target = prev
                self._seat_prev_target = None
                if body.get("prev_high_water") is not None:
                    self.high_water = float(body["prev_high_water"])
                self._freeze_release("frozen", f"transfer:{rollback_of}")
                self._freeze_release("opens_frozen", f"transfer:{rollback_of}")
                self.log_event("SEAT_TRANSFER", ref=transfer_id, payload=payload)
                self.publish_snapshot()
                return {"ok": True, "transfer_id": transfer_id, "rollback": True,
                        "target_restored": bool(prev),
                        "frozen": self.frozen, "opens_frozen": self.opens_frozen}
            # 正向换绑：冻结账户 → 事件 → high_water 重置 → 清旧靶
            payload["prev_target"] = dict(self.current_target) if self.current_target else None
            payload["frozen_before"] = bool(self.frozen)
            payload["opens_frozen_before"] = bool(self.opens_frozen)
            payload["opens_frozen_day_index_before"] = self._opens_frozen_day_index
            payload["prev_high_water"] = self.high_water
            self._freeze_add("frozen", f"transfer:{transfer_id}")
            self._freeze_add("opens_frozen", f"transfer:{transfer_id}")
            self.high_water = eq
            self.day_ref_equity = eq
            self._seat_prev_target = dict(self.current_target) if self.current_target else None
            self.current_target = None
            self.log_event("SEAT_TRANSFER", ref=transfer_id, payload=payload)
            self.publish_snapshot()
            return {"ok": True, "transfer_id": transfer_id,
                    "nav": payload["nav"], "cash": payload["cash"],
                    "positions": len(positions), "frozen": True}

    # ---- B 方案：冻结来源注册表（来源集合在 → 有效布尔 True）----
    def _freeze_add(self, kind, src):
        if kind == "frozen":
            self._frozen_src.add(src)
            self.frozen = True
        else:
            self._opens_frozen_src.add(src)
            self.opens_frozen = True

    def _freeze_release(self, kind, src):
        if kind == "frozen":
            self._frozen_src.discard(src)
            self.frozen = bool(self._frozen_src)
        else:
            self._opens_frozen_src.discard(src)
            self.opens_frozen = bool(self._opens_frozen_src)
            if not self._opens_frozen_src:
                self._opens_frozen_day_index = None

    def freeze(self, scope="all", reason="", extra=None, source="admin"):
        with self.lock:
            if scope == "all":
                self._freeze_add("frozen", source)
            else:
                self._freeze_add("opens_frozen", source)
            payload = {"reason": reason, "source": source}
            if extra:
                payload.update(extra)
            self.log_event("FREEZE", ref=scope, payload=payload)
            return {"ok": True, "frozen": scope}

    def _resume(self, reason=""):
        # bar-resumed：只释放 bar_stale 来源，其余来源保持（重放 RESUME ref=stale 同义）
        self._freeze_release("frozen", "bar_stale")
        self.log_event("RESUME", ref="stale", payload={"reason": reason})

    def resume(self, reason="admin"):
        with self.lock:
            cleared_opens = self.opens_frozen
            self._frozen_src.clear()
            self._opens_frozen_src.clear()
            self.frozen = False
            self.opens_frozen = False
            self._opens_frozen_day_index = None
            self._stop_loss_fired = False   # v2：resume 同时解除止损冻结
            self.log_event("RESUME", ref="all", payload={
                "reason": reason, "opens_frozen_cleared": bool(cleared_opens)})
            return {"ok": True, "opens_frozen_cleared": bool(cleared_opens)}

    # ---------------------------------------------------------- 行情断流感知

    LUNCH_START_MIN = 11 * 60 + 30
    LUNCH_END_MIN = 13 * 60
    SESSION_START = "09:15"
    SESSION_END = "15:00"

    def _wall_clock(self):
        ov = getattr(self, "_clock_override", None)
        if callable(ov):
            w = ov()
        else:
            fake = os.environ.get("ARENA_FAKE_CLOCK")
            w = datetime.fromisoformat(fake) if fake else now_cn()
        if w.tzinfo is None:
            w = w.replace(tzinfo=CN_TZ)
        return w

    def _maybe_stale_freeze(self, trigger=""):
        last_bar = max((b["ts"] for b in self.bars.values()), default=None)
        if not last_bar:
            return
        try:
            t = datetime.fromisoformat(last_bar)
            if t.tzinfo is None:
                t = t.replace(tzinfo=CN_TZ)
            wall = self._wall_clock()
            wmin = wall.hour * 60 + wall.minute
            hms = wall.strftime("%H:%M")
            in_lunch = self.LUNCH_START_MIN <= wmin < self.LUNCH_END_MIN
            in_session = (self.SESSION_START <= hms <= self.SESSION_END
                          and wall.weekday() < 5)
            overlap = 0.0
            if t.date() == wall.date():
                lunch_s = wall.replace(hour=11, minute=30, second=0, microsecond=0)
                lunch_e = wall.replace(hour=13, minute=0, second=0, microsecond=0)
                lo = max(t, lunch_s)
                hi = min(wall, lunch_e)
                if hi > lo:
                    overlap = (hi - lo).total_seconds()
            hh, mm = self.SESSION_START.split(":")
            ss = wall.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
            base = t if t >= ss else ss
            age = (wall - base).total_seconds() - overlap
            stale_sec = self.cfg["bar_stale_freeze_seconds"]
            if in_session and not in_lunch and age > stale_sec and not self.frozen:
                self.freeze(scope="all", reason="bar_stale", source="bar_stale", extra={
                    "stale_age_sec": round(age, 3),
                    "stale_threshold_sec": stale_sec,
                    "wall_ts": wall.isoformat(),
                    "last_bar_ts": last_bar,
                    "lunch_overlap_sec": round(overlap, 3),
                    "trigger": trigger,
                    "age_basis": "session_start_zero"})
        except (ValueError, TypeError):
            pass

    def status(self):
        last_bar = max((b["ts"] for b in self.bars.values()), default=None)
        wall = self._wall_clock()
        return {"ok": True, "frozen": self.frozen, "opens_frozen": self.opens_frozen,
                "snapshot_seq": self.snapshot_seq,
                "day_ref_equity": round(self.day_ref_equity, 2),
                "equity": round(self.equity(), 2),
                "day_pnl": round(self.equity() / self.day_ref_equity - 1, 5)
                if self.day_ref_equity else 0.0,
                "total_dd": round(self.equity() / self.high_water - 1, 5),
                "last_bar_ts": last_bar, "open_orders":
                    sum(1 for o in self.orders.values() if o["state"] == "open"),
                "ts": wall.isoformat()}


# ---------------------------------------------------------------- HTTP 层

class Handler(BaseHTTPRequestHandler):
    engine: Engine = None

    ACCESS_LOG = None

    def log_message(self, fmt, *args):
        try:
            line = '%s %s %s %s\n' % (self.log_date_time_string(),
                                      self.address_string(), self.command, self.path)
        except Exception:
            return
        f = Handler.ACCESS_LOG
        if f:
            try:
                f.write(line)
                f.flush()
            except Exception:
                pass

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _auth(self, role):
        tok = self.headers.get("X-Api-Token")
        if not tok and self.path and "token=" in self.path:
            import re
            m = re.search(r"[?&]token=([^&]+)", self.path)
            tok = m.group(1) if m else None
        return bool(tok) and tok == self.engine.secrets.get(role)

    def do_GET(self):
        path = self.path.split("?")[0]
        e = self.engine
        if path == "/":
            return self._json(200, {
                "protocol": "arena-engine/2", "name": "股票赛场引擎",
                "contract": "POST /target {strategy_version, targets:[{symbol,weight}], reason}",
                "contract_v2": "POST /order {client_order_id, symbol, side:buy|sell, type:market|limit|stop|cond, qty|weight, limit_price?, stop_price?, cond?{price_above|price_below}, strategy_version, reason, source?:manual|auto}; POST /order/cancel {order_id|client_order_id}; GET /orders; GET /attribution（派生归因，非权威）",
                "contract_v131": "POST /target targets[] 项可选 note（字符串≤2KB，原样持久、撮合忽略、不索引不检索）；POST /order 可选 source∈{manual,auto} 缺省 manual，非法拒 source_not_allowed 零订单零事件",
                "reads": ["/status", "/snapshot", "/positions", "/targets", "/events", "/orders"],
                "admin": ["POST /admin/freeze|resume|flow|kill|seat_transfer（admin_token；flow=资金流转，规则 §6.1；kill=全冻结+撤全部挂单；seat_transfer=联赛席位换绑，规则 §6.2）"],
                "note": "读接口公开免票；/target 需 owner_token；/bars 需 feed_token"})
        if path == "/status":
            return self._json(200, e.status())
        if path == "/snapshot":
            e._maybe_stale_freeze(trigger="GET /snapshot")
            return self._json(200, {"ok": True, **e.snapshot_dict()})
        if path == "/positions":
            return self._json(200, {"ok": True,
                                    "positions": e.snapshot_dict()["positions"],
                                    "cash": round(e.cash, 2)})
        if path == "/targets":
            rows = e.db.execute(
                "SELECT target_id, ts, state, strategy_version, reason FROM targets "
                "ORDER BY id DESC LIMIT 100").fetchall()
            return self._json(200, {"ok": True, "current": e.current_target, "targets": [
                {"target_id": r["target_id"], "ts": r["ts"], "state": r["state"],
                 "strategy_version": r["strategy_version"], "reason": r["reason"]}
                for r in rows]})
        if path == "/orders":
            q = dict(p.split("=", 1) for p in self.path.split("?")[1].split("&")
                     if "=" in p) if "?" in self.path else {}
            return self._json(200, e.orders_view(state=q.get("state"),
                                                 symbol=q.get("symbol")))
        if path == "/attribution":
            return self._json(200, e.attribution_view())
        if path == "/events":
            e._maybe_stale_freeze(trigger="GET /events")
            import re
            q = dict(p.split("=", 1) for p in self.path.split("?")[1].split("&")
                     if "=" in p) if "?" in self.path else {}
            since = int(q.get("since_id", 0))
            typ = q.get("type")
            sql = "SELECT id,ts,type,ref,payload FROM events WHERE id>?"
            args = [since]
            if typ:
                sql += " AND type=?"
                args.append(typ)
            rows = e.db.execute(sql + " ORDER BY id LIMIT 500", args).fetchall()
            return self._json(200, {"ok": True, "events": [
                {"id": r["id"], "ts": r["ts"], "type": r["type"], "ref": r["ref"],
                 "payload": json.loads(r["payload"])} for r in rows]})
        return self._json(404, {"ok": False, "error": "not_found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        e = self.engine
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            return self._json(400, {"ok": False, "error": "bad_json"})
        role_by_path = {"/target": "owner_token", "/bars": "feed_token",
                        "/order": "owner_token",
                        "/admin/freeze": "admin_token", "/admin/resume": "admin_token",
                        "/admin/flow": "admin_token", "/admin/action": "admin_token",
                        "/admin/kill": "admin_token",
                        "/admin/seat_transfer": "admin_token"}
        role = None
        for p, r in role_by_path.items():
            if path.startswith(p):
                role = r
        if role and not self._auth(role):
            return self._json(403, {"ok": False, "error": "bad_token"})
        if path == "/bars":
            e._maybe_stale_freeze(trigger="POST /bars")
        try:
            return self._dispatch(e, path, body)
        except Exception as ex:
            e.log_event("ENGINE_ERROR", ref=str(body.get("target_id") or path),
                        payload={"error": repr(ex)})
            return self._json(500, {"ok": False, "error": "engine_error",
                                    "detail": repr(ex)})

    def _dispatch(self, e, path, body):
        if path == "/target":
            return self._json(200, e.submit_target(body))
        if path in ("/order", "/orders"):          # 主名 /order（公示 v1.3.0-draft）；/orders 兼容别名
            return self._json(200, e.submit_order(body))
        if path in ("/order/cancel", "/orders/cancel"):
            r = e.cancel_order(order_id=body.get("order_id"),
                               client_order_id=body.get("client_order_id"))
            return self._json(200 if r.get("ok") else 400, r)
        if path == "/admin/kill":
            return self._json(200, e.kill(body.get("reason", "admin")))
        if path == "/bars":
            bars = body.get("bars") or []
            if not isinstance(bars, list):
                return self._json(400, {"ok": False, "error": "bars_must_be_list"})
            return self._json(200, {"ok": True, **e.feed_bars(bars)})
        if path == "/admin/freeze":
            return self._json(200, e.freeze(body.get("scope", "all"),
                                            body.get("reason", "")))
        if path == "/admin/resume":
            return self._json(200, e.resume(body.get("reason", "admin")))
        if path == "/admin/flow":
            r = e.apply_flow(body.get("delta"), body.get("reason", ""),
                             body.get("flow_id", ""), body.get("flow_cost"))
            return self._json(200 if r.get("ok") else 400, r)
        if path == "/admin/seat_transfer":
            r = e.seat_transfer(body)
            return self._json(200 if r.get("ok") else 400, r)
        if path == "/admin/action":
            # 手工补公司行动（喂价漏了/事件表错了时的应急口）
            r = e.apply_action(str(body.get("symbol", "")).lower(),
                               body.get("share_mult", 1.0), body.get("cash_div", 0.0),
                               note=body.get("reason", "manual"), date=body.get("date", ""))
            return self._json(200 if r.get("ok") else 400, r)
        return self._json(404, {"ok": False, "error": "not_found"})


def main():
    import re
    port = int(os.environ.get("ARENA_ENGINE_PORT", "9100"))
    data = os.environ.get("ARENA_ENGINE_DATA") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "data", f"p{port}")
    os.makedirs(data, exist_ok=True)
    faulthandler.enable(file=open(f"{data}/core.log", "w"), all_threads=True)
    eng = Engine(data_dir=data)
    Handler.engine = eng
    Handler.ACCESS_LOG = open(f"{data}/access.log", "a", encoding="utf-8")
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"arena_engine :{port} data={data}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
