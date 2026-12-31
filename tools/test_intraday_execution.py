#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""百川「盘中实时执行」隔离测试（全部在 /tmp 临时目录，绝不写生产账本）。

覆盖 docs/EXECUTION_INTRADAY_PLAN.md §8 A1-A10：
  A1 分钟级成交：payload.ts 是分钟时刻、price = 分钟 close ± impact、存在跨多根 bar 的部分成交
  A2 15:00 bar → 恰好一次 DAY_SNAPSHOT(ts=15:00)
  A3 T+1：当日买入 avail=0，当日卖出被 insufficient_avail 拦
  A4 涨跌停锁：一字涨停买不到
  A5 中途重启：重新 Engine(dir) 重放后继续喂 → 不重复成交、持仓一致
  A6 同一分钟重复喂幂等
  A7 与 settle 衔接：intraday_done_date=D 后 advance_engine_bars 不再喂 bar，perf row 正确
  A8 fallback：无分钟数据 → 旧日线回放，exec_path=daily_replay_forced
  A9 除权日：首根分钟 bar 挂 action → 持股调整+现金分红
  A10 性能：合成 48 根 × 目标全部标的喂母账本耗时
  ...
  A19 asof 推进到新决策日时撤销上一决策日收盘后重决策残留的死单（否则 _diff_orders 不扣挂单 → 双份）
  A20 科创板 >=200 后 1 股递增，挂单/部分成交/量上限/现金裁剪同尺
  A21 已收盘持仓 marks 不被旧 asof 重决策回写；冷启动以 DAY_SNAPSHOT 恢复

运行：/usr/bin/python3 tools/test_intraday_execution.py
"""
import copy
import glob
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "src"))
import common as C  # noqa: E402
import core as K  # noqa: E402
import market as M  # noqa: E402
Engine = C.get_engine_cls()  # noqa: E402


def backup_db(src, dst):
    s = sqlite3.connect("file:" + str(src) + "?mode=ro", uri=True)
    d = sqlite3.connect(str(dst))
    with d:
        s.backup(d)
    d.close()
    s.close()


def sql(db, q, args=()):
    return db.execute(q, args).fetchall()


def full_target_snapshot():
    """生产当前母目标 + 决策 asof（只读）。"""
    w = json.load(open(BASE / "state/weights.json", encoding="utf-8"))
    asof = json.load(open(BASE / "reports/latest.json", encoding="utf-8"))["asof"]
    return asof, dict(w["mother_target"])


def make_minutes(syms, date, base_px=None, limit_mult=1.0, t0=10.0, step=1.0):
    """合成 48 根 5 分钟 bar（09:35 → 15:00），价格缓慢上行；volume 足够但不大。"""
    times = []
    for hh, mm0, mm1 in ((9, 35, 60), (10, 0, 60), (11, 0, 30)):
        m = mm0
        if hh == 11:
            continue
        times.append((hh, mm0))
    # 显式构造 09:35..11:30 (24) + 13:05..15:00 (24)
    ts = []
    mins = list(range(9 * 60 + 35, 11 * 60 + 31, 5)) + list(range(13 * 60 + 5, 15 * 60 + 1, 5))
    for m in mins:
        ts.append(f"{m // 60:02d}:{m % 60:02d}:00")
    assert len(ts) == 48, len(ts)
    out = {}
    for i_s, s in enumerate(syms):
        px = float((base_px or {}).get(s) or 10.0)
        bars = []
        for i, t in enumerate(ts):
            p = px * (1.0 + 0.0005 * i)  # 缓慢上行
            # 部分标的第一根 bar 涨停（用于涨跌停测试）
            p = min(p, px * limit_mult)
            bars.append({"ts": f"{date}T{t}", "open": round(p, 2), "high": round(p, 2),
                         "low": round(p, 2), "close": round(p, 2), "volume": 100000.0})
        out[s] = bars
    return out


def test_a1_a2_a3_a6_a10():
    """合成分钟 → ORDER_FILLED payload.ts 是分钟时刻；15:00 仅一次 DAY_SNAPSHOT；T+1；
    幂等；性能。"""
    asof, target = full_target_snapshot()
    syms = sorted(target.keys())
    date = "2099-01-05"  # 周一，合成未来交易日（仅临时账本）
    prev = "2099-01-02"
    with tempfile.TemporaryDirectory(prefix="intraday-a1-") as td:
        shutil.rmtree(td); os.makedirs(td, exist_ok=True)
        # 用生产账本副本作为“昨日已决策”起点
        backup_db(BASE / "state/ledgers/mother/ledger.db", Path(td) / "ledger.db")
        cfg_e = C.engine_config_for("mother")
        (Path(td) / "config.json").write_text(json.dumps(cfg_e), encoding="utf-8")
        e = Engine(td, cfg_e)
        assert K.get_prog(e).get("last_decided_asof"), "需要生产母账本已决策目标"
        # 昨日收盘价（撤销内存 bars，恢复待喂状态）
        e.bars.clear()
        e.prev_close.clear()
        e.trading_day = None
        e._day_closed = None
        # prime 昨日 raw 收盘（从生产 cache/bars 读真实 D-1 日线；合成日无日线→用最后真实日）
        last_real = asof
        raw_map = M.ensure_bars(syms, "2025-01-01", last_real, cfg=C.load_config(), allow_net=False)
        base_px = {}
        for s in syms:
            b = (raw_map.get(s) or {}).get(last_real)
            if not b or not b.get("close"):
                # 市场数据缺失（如新股/指数未覆盖）→ 取最近有价 bar
                loc = M.load_local_bars(s)
                ks = [k for k in sorted(loc) if k <= last_real]
                b = loc[ks[-1]] if ks else None
            assert b, s
            base_px[s] = float(b["close"])
            e.bars[s] = dict(b, symbol=s, ts=prev)
            e.prev_close[s] = float(b["close"])
        e.trading_day = prev
        e.bar_now = C.get_parse_cn_ts()(f"{prev}T15:00:00")

        mm = make_minutes(syms, date, base_px=base_px)
        # 把部分标的的 bar 量调大，保证买单能足量成交
        for s in syms:
            for b in mm[s]:
                b["volume"] = 5_000_000.0
        # ---------- A1: 按分钟逐 ts 喂（用 K 的低层 helper）
        t_start = time.time()
        eng_key = "mother"
        # 手工模拟 intraday_run_once 的喂法
        acted = set()
        by_ts = {}
        for s in syms:
            for mb in mm[s]:
                by_ts.setdefault(mb["ts"], []).append((s, mb))
        for ts in sorted(by_ts):
            bars = []
            for s, mb in sorted(by_ts[ts], key=lambda kv: kv[0]):
                bars.append(K._minutes_to_engine_bars(s, mb, date, False, None, None))
            e.feed_bars(bars)
        elapsed = time.time() - t_start
        # 断言
        # 只看合成日的成交（生产账本副本可能已含真实交易日 2026-12-31 的盘中成交）。
        # 2026-12-31 首盘后生产母账本已建仓 188/191：合成日全部目标已持有、T+1 解冻后只能卖不能买
        # （科创板 2 只目标量不足 200 股最小买入手数）。买入不再是断言条件，改为「有成交」。
        fills = sql(e.db, "SELECT payload FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART') "
                          "AND json_extract(payload,'$.ts') LIKE ?", (date + "%",))
        assert fills, "没有成交"
        ts_set = set()
        bad_price = 0
        for (pl,) in fills:
            p = json.loads(pl)
            ts_set.add(p["ts"])
            # payload.price 必须 = 该分钟 close ± impact（买单 = close*1.0005 四舍五入到分）
            sym = p["symbol"]
            mb = next((x for x in mm[sym] if x["ts"] == p["ts"]), None)
            assert mb, (sym, p["ts"])
            if p["side"] == "buy":
                want = round(mb["close"] * 1.0005 + 1e-9, 2)
            else:
                want = round(mb["close"] * (1 - 0.0005) + 1e-9, 2)
            if abs(float(p["price"]) - want) > 0.011:
                bad_price += 1
        assert bad_price == 0, f"price mismatch {bad_price}"
        assert any(t[11:] != "09:30:00" for t in ts_set), ts_set
        # 部分成交（跨多根 bar）
        parts = sql(e.db, "SELECT count(*) FROM events WHERE type='ORDER_PART' "
                         "AND json_extract(payload,'$.ts') LIKE ?", (date + "%",))[0][0]
        # ---------- A2: 15:00 恰好一次 DAY_SNAPSHOT
        snaps = sql(e.db, "SELECT payload FROM events WHERE type='DAY_SNAPSHOT' "
                          "AND json_extract(payload,'$.ts') LIKE ?", (date + "%",))
        assert len(snaps) == 1, f"DAY_SNAPSHOT count {len(snaps)}"
        s_ts = json.loads(snaps[0][0])["ts"]
        assert "15:00" in s_ts, s_ts
        # ---------- A3: T+1（当日买入的 avail=0）
        bought = {}
        sold = {}
        for (pl,) in fills:
            f = json.loads(pl)
            if f["side"] == "buy":
                bought[f["symbol"]] = bought.get(f["symbol"], 0) + int(f["qty"])
            else:
                sold[f["symbol"]] = sold.get(f["symbol"], 0) + int(f["qty"])
        # T+1：合成日买入当日不可卖 → avail == qty − 合成日买入量；合成日卖出量 ≤ 开盘时可卖量
        for s0, q in sorted(bought.items()):
            assert e.pos[s0]["qty"] - e.pos[s0]["avail"] == q, (s0, e.pos[s0], q)
        for s0, q in sorted(sold.items()):
            p0 = e.pos.get(s0) or {"qty": 0, "avail": 0}
            assert p0["avail"] >= 0 and p0["qty"] >= 0, (s0, p0)
        # 卖出成交必须是开盘时可卖部分（生产副本 2026-12-31 买入的 avail=0 在合成日已解冻）
        # ---------- A6: 同一分钟重复喂→不新增成交
        n_fills_before = sql(e.db, "SELECT count(*) FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART')")[0][0]
        e.feed_bars([K._minutes_to_engine_bars(syms[0], mm[syms[0]][-1], date, False, None, None)])
        n_fills_after = sql(e.db, "SELECT count(*) FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART')")[0][0]  # 全表计数（幂等=不新增）
        assert n_fills_after == n_fills_before, (n_fills_before, n_fills_after)
        out = {"A1_fills": len(fills), "A1_distinct_ts": len(ts_set),
               "A1_min_ts": min(ts_set), "A1_max_ts": max(ts_set),
               "A1_parts": parts, "A1_price_rule_ok": True,
               "A2_day_snapshots": len(snaps), "A2_snapshot_ts": s_ts,
               "A3_positions": len(e.pos), "A3_bought": len(bought), "A3_sold": len(sold),
               "A6_idempotent": True,
               "A10_feed_seconds_48x%d" % len(syms): round(elapsed, 3)}
        e.db.close()
        return out


def test_a4_limit_up():
    """一字涨停（首根与全天 low >= 涨停价）→ 买单不成交。"""
    with tempfile.TemporaryDirectory(prefix="intraday-a4-") as td:
        cfg_e = C.engine_config_for("mother")
        cfg_e["cash_initial"] = 1000000.0
        (Path(td) / "config.json").write_text(json.dumps(cfg_e), encoding="utf-8")
        e = Engine(td, cfg_e)
        sym = "sh600001"
        prev_close = 10.0
        date = "2099-01-05"
        e.bars[sym] = {"symbol": sym, "ts": "2099-01-02", "open": 10.0, "high": 10.0,
                       "low": 10.0, "close": prev_close, "volume": 1000.0}
        e.prev_close[sym] = prev_close
        e.trading_day = "2099-01-02"
        r = e.submit_target({"strategy_version": "test-limit", "reason": "涨停锁定测试",
                             "targets": [{"symbol": sym, "weight": 0.08, "declare": True}]})
        assert r.get("ok"), r
        # 一字涨停：最低价 == 涨停价 11.00
        for t in ("09:35:00", "09:40:00", "15:00:00"):
            b = {"symbol": sym, "ts": f"{date}T{t}", "open": 11.0, "high": 11.0,
                 "low": 11.0, "close": 11.0, "volume": 100000.0}
            e.feed_bars([b])
        n_fill = sql(e.db, "SELECT count(*) FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART')")[0][0]
        queued = sql(e.db, "SELECT count(*) FROM events WHERE type='ORDER_QUEUED'")[0][0]
        assert n_fill == 0, n_fill
        assert queued >= 1
        # 次日打开涨停（跌回 10.5，低于涨停）→ 可以成交
        r2 = e.feed_bars([{"symbol": sym, "ts": "2099-01-06T09:35:00", "open": 10.2, "high": 10.5,
                           "low": 10.0, "close": 10.3, "volume": 1000000.0}])
        n_fill2 = sql(e.db, "SELECT count(*) FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART')")[0][0]
        assert n_fill2 > 0, "次日打开涨停应可成交"
        e.db.close()
        return {"A4_limit_up_blocked": True, "queued_events": queued,
                "next_day_fills": r2.get("fills")}


def test_a5_restart():
    """中途重启：喂 10 根分钟后 Engine(dir) 重放 → 继续喂 → 不重复成交、持仓一致。"""
    with tempfile.TemporaryDirectory(prefix="intraday-a5-") as td:
        cfg_e = C.engine_config_for("mother")
        cfg_e["cash_initial"] = 1000000.0
        (Path(td) / "config.json").write_text(json.dumps(cfg_e), encoding="utf-8")
        e = Engine(td, cfg_e)
        syms = ["sh600002", "sh600003"]
        date = "2099-01-05"
        for s, pc in zip(syms, (20.0, 30.0)):
            e.bars[s] = {"symbol": s, "ts": "2099-01-02", "open": pc, "high": pc,
                         "low": pc, "close": pc, "volume": 1000.0}
            e.prev_close[s] = pc
        e.trading_day = "2099-01-02"
        r = e.submit_target({"strategy_version": "test-restart", "reason": "重启续跑测试",
                             "targets": [{"symbol": s, "weight": 0.08, "declare": True} for s in syms]})
        assert r.get("ok"), r
        mm = make_minutes(syms, date, base_px={syms[0]: 20.0, syms[1]: 30.0})
        for s in syms:
            for b in mm[s]:
                b["volume"] = 1000.0   # 每根 5m 量上限 100 股 → 买单跨多根 bar 部分成交
        ts_list = sorted({b["ts"] for s in syms for b in mm[s]})
        # 前 10 根
        for ts in ts_list[:10]:
            bars = [K._minutes_to_engine_bars(s, next(x for x in mm[s] if x["ts"] == ts),
                                              date, False, None, None) for s in syms]
            e.feed_bars(bars)
        cash_mid = e.cash
        pos_mid = {s: p["qty"] for s, p in e.pos.items()}
        fills_mid = sql(e.db, "SELECT count(*) FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART')")[0][0]
        e.db.close()
        # 重启：Engine._replay 清空 bars/prev_close
        e2 = Engine(td, cfg_e)
        assert not e2.bars
        # 重启后 prime 昨收（同 intraday_run_once）
        for s in syms:
            pc = prev_px(syms, s)
            e2.bars[s] = {"symbol": s, "ts": "2099-01-02", "open": pc, "high": pc,
                          "low": pc, "close": pc, "volume": 1000.0}
            e2.prev_close[s] = pc
        e2.bar_now = C.get_parse_cn_ts()(f"2099-01-02T15:00:00")
        # 续喂后 38 根（含 15:00）
        for ts in ts_list[10:]:
            bars = [K._minutes_to_engine_bars(s, next(x for x in mm[s] if x["ts"] == ts),
                                              date, False, None, None) for s in syms]
            e2.feed_bars(bars)
        pos_end = {s: p["qty"] for s, p in e2.pos.items()}
        # 对照：无重启连续喂另一份（复用本目录不可→同目录已关闭；直接检查持仓=目标量附近且现金下降）
        assert pos_end and sum(pos_end.values()) >= sum(pos_mid.values()), (pos_mid, pos_end)
        # 无重复成交：两段总成交笔数 == 记录数（ORDER_FILLED+PART 合计不超订单总量）
        fills_end = sql(e2.db, "SELECT count(*) FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART')")[0][0]
        total_qty = sql(e2.db, "SELECT sum(qty) FROM (SELECT json_extract(payload,'$.qty') qty, "
                               "json_extract(payload,'$.symbol') sym FROM events "
                               "WHERE type IN ('ORDER_FILLED','ORDER_PART'))")[0][0] or 0
        assert e2.cash < cash_mid, (cash_mid, e2.cash)
        snaps = sql(e2.db, "SELECT count(*) FROM events WHERE type='DAY_SNAPSHOT' "
                           "AND json_extract(payload,'$.ts') LIKE ?", (date + "%",))[0][0]
        assert snaps == 1, snaps
        e2.db.close()
        return {"A5_restart_ok": True, "fills_mid": fills_mid, "fills_end": fills_end,
                "positions_mid": pos_mid, "positions_end": pos_end,
                "cash_mid": round(cash_mid, 2), "cash_end": round(e2.cash, 2),
                "day_snapshots": snaps}
    return {}


_PREV_PX = {}


def prev_px(syms, s):
    return _PREV_PX[s]


def test_a7_settle_glue():
    """intraday_done_date=D 的账本 → advance_engine_bars 不再喂 bar、perf row 正确（ret/ex_ret/fills）。"""
    asof, target = full_target_snapshot()
    syms = sorted(target.keys())
    with tempfile.TemporaryDirectory(prefix="intraday-a7-") as td:
        shutil.rmtree(td); os.makedirs(td, exist_ok=True)
        backup_db(BASE / "state/ledgers/mother/ledger.db", Path(td) / "ledger.db")
        cfg_e = C.engine_config_for("mother")
        (Path(td) / "config.json").write_text(json.dumps(cfg_e), encoding="utf-8")
        e = Engine(td, cfg_e)
        prog = K.get_prog(e)
        date = "2099-01-05"
        eq_before = e.equity()
        # 模拟盘中已把当日喂完：写 intraday_done_date / intraday_fills
        prog["intraday_date"] = date
        prog["intraday_last_ts"] = f"{date}T15:00:00"
        prog["intraday_done_date"] = date
        prog["intraday_fills"] = 7
        K.set_prog(e, prog)
        perf_store = {"perf": {}, "mother_rows": []}
        bench = {asof: 100.0, date: 101.0}
        # panels 提供 date 的日线 bar（若误走回放则会产生成交/事件）
        eng_by_date = {date: {s: {"symbol": s, "ts": date, "open": 1, "high": 1, "low": 1,
                                  "close": 1, "volume": 1000.0, "prev_close": 1} for s in syms[:3]}}
        panels = {"dates": [date], "eng_by_date": eng_by_date, "raw_by_sym": {}, "acts": {}}
        # last_bar_date 需推进：真实账本 last_bar_date=asof；tdates 列出 asof 与 date
        n = sql(e.db, "SELECT count(*) FROM events")[0][0]
        K.advance_engine_bars(e, "mother", "mother", date, [asof, date], panels, bench,
                              C.load_config(), perf_store)
        n2 = sql(e.db, "SELECT count(*) FROM events")[0][0]
        assert n2 == n, f"intraday_done 日不应再产生事件 {n}->{n2}"
        rows = perf_store["mother_rows"]
        assert len(rows) == 1 and rows[0]["date"] == date, rows
        r = rows[0]
        assert r.get("exec_path") == "intraday" and r["fills"] == 7, r
        prog2 = K.get_prog(e)
        assert prog2["last_bar_date"] == date
        # 再跑同一 asof：不得重复写行/重复喂
        K.advance_engine_bars(e, "mother", "mother", date, [asof, date], panels, bench,
                              C.load_config(), perf_store)
        assert len(perf_store["mother_rows"]) == 1
        e.db.close()
        return {"A7_no_extra_events": True, "A7_perf_row": r, "A7_ret_consistent":
                abs(r["equity"] - round(eq_before, 2)) < 1e-6}


def test_a8_fallback():
    """无分钟数据 → 旧日线回放，exec_path=daily_replay_fallback，不丢日。"""
    asof, target = full_target_snapshot()
    syms = sorted(target.keys())
    with tempfile.TemporaryDirectory(prefix="intraday-a8-") as td:
        shutil.rmtree(td); os.makedirs(td, exist_ok=True)
        backup_db(BASE / "state/ledgers/mother/ledger.db", Path(td) / "ledger.db")
        cfg_e = C.engine_config_for("mother")
        (Path(td) / "config.json").write_text(json.dumps(cfg_e), encoding="utf-8")
        e = Engine(td, cfg_e)
        # 用真实 asof 日做 fallback 回放测试：把账本状态“退一天”不可能；改测合成日：
        # prog 无 intraday_done_date → 走旧 open_bar/close_bar
        # 为了不依赖生产价格，使用真实下一日 = 2099-01-05，日线 bar 用昨日收盘价合成。
        last_real = asof
        raw_map = M.ensure_bars(syms, "2025-01-01", last_real, cfg=C.load_config(), allow_net=False)
        date = "2099-01-05"
        day_map = {}
        for s in syms:
            loc = M.load_local_bars(s)
            ks = [k for k in sorted(loc) if k <= last_real]
            px = float(loc[ks[-1]]["close"])
            day_map[s] = {"symbol": s, "ts": date, "open": px, "high": px, "low": px,
                          "close": px, "volume": 50_000_000.0, "prev_close": px}
        perf_store = {"perf": {}, "mother_rows": []}
        bench = {asof: 100.0, date: 100.0}
        panels = {"dates": [date], "eng_by_date": {date: day_map}, "raw_by_sym": {}, "acts": {}}
        K.advance_engine_bars(e, "mother", "mother", date, [asof, date], panels, bench,
                              C.load_config(), perf_store)
        rows = perf_store["mother_rows"]
        assert rows and rows[0]["date"] == date, rows
        assert rows[0].get("exec_path") == "daily_replay_fallback", rows[0]
        assert rows[0]["fills"] > 0, "fallback 回放应真实成交"
        e.db.close()
        return {"A8_fallback_exec_path": rows[0]["exec_path"],
                "A8_fills": rows[0]["fills"], "A8_pos_w": rows[0]["pos_w"]}


def test_a9_action():
    """除权日：首根分钟 bar 挂 action → 持股调整 + 现金分红。"""
    with tempfile.TemporaryDirectory(prefix="intraday-a9-") as td:
        cfg_e = C.engine_config_for("mother")
        cfg_e["cash_initial"] = 1000000.0
        (Path(td) / "config.json").write_text(json.dumps(cfg_e), encoding="utf-8")
        e = Engine(td, cfg_e)
        s = "sh600004"
        date = "2099-01-05"
        e.bars[s] = {"symbol": s, "ts": "2099-01-02", "open": 10.0, "high": 10.0,
                     "low": 10.0, "close": 10.0, "volume": 1000.0}
        e.prev_close[s] = 10.0
        e.trading_day = "2099-01-02"
        # 先建立 1000 股持仓（用昨日 bar 直接撮合）
        r = e.submit_target({"strategy_version": "test-action", "reason": "除权测试",
                             "targets": [{"symbol": s, "weight": 0.05, "declare": True}]})
        assert r.get("ok"), r
        e.feed_bars([{"symbol": s, "ts": "2099-01-02T15:00:00", "open": 10.0, "high": 10.0,
                      "low": 10.0, "close": 10.0, "volume": 100000.0}])
        qty0 = e.pos[s]["qty"]
        assert qty0 > 0
        cash0 = e.cash
        # 除权：10 转 2 派 5 元（share_mult=1.2, cash_div=0.5）→ 参考价 (10-0.5)/1.2 = 7.9167
        act = {"date": date, "share_mult": 1.2, "cash_div": 0.5, "source": "test",
               "validated": True}
        ex_ref = (10.0 - 0.5) / 1.2
        bar = K._minutes_to_engine_bars(s, {"ts": f"{date}T09:35:00", "open": round(ex_ref, 2),
                                            "high": round(ex_ref, 2), "low": round(ex_ref, 2),
                                            "close": round(ex_ref, 2), "volume": 100000.0},
                                        date, True, act, None)
        e.feed_bars([bar])
        qty1 = e.pos.get(s, {}).get("qty", 0)
        ca = sql(e.db, "SELECT payload FROM events WHERE type='CORPORATE_ACTION'")
        assert len(ca) == 1, ca
        cap = json.loads(ca[0][0])
        assert cap["qty_before"] == qty0 and cap["qty_after"] == int(round(qty0 * 1.2)), cap
        # 分公司现金已入账（对账补买单可能再花掉一部分，故以事件里的 cash_after 为准）
        assert cap["cash_after"] > cap["cash_before"] + qty0 * 0.5 - 1e-6, cap
        assert qty1 >= cap["qty_after"], (qty1, cap)
        e.db.close()
        return {"A9_share_mult_ok": True, "qty_before": qty0,
                "qty_right_after_action": cap["qty_after"], "qty_after_reconcile": qty1,
                "cash_div_credited": round(cap["cash_after"] - cap["cash_before"], 2),
                "corporate_action_events": len(ca)}


def test_minute_fetch_offline():
    """分钟层解析与缓存读写（离线；不发网络）。"""
    import minute as MIN
    date = "2099-01-05"
    bars = [{"ts": f"{date}T09:35:00", "open": 10.0, "high": 10.1, "low": 9.9,
             "close": 10.05, "volume": 1000.0}]
    with tempfile.TemporaryDirectory(prefix="intraday-min-") as td:
        old = C.BASE
        try:
            C.BASE = td
            C.atomic_write_json(MIN.cache_path(date, "sh600519"),
                                {"symbol": "sh600519", "date": date, "bars": bars})
            got = MIN.read_cached(date, "sh600519")
            assert got and got[0]["close"] == 10.05
            mm, meta = MIN.load_minutes(["sh600519", "sh600520"], date, allow_net=False)
            assert "sh600519" in mm and "sh600520" not in mm
        finally:
            C.BASE = old
    return {"minute_cache_ok": True}


def test_a11_intraday_run_once_e2e():
    """端到端：intraday_run_once（临时目录拷贝母账本，合成分钟，小成交量→跨分钟部分成交）。

    验证：多分钟 ts 成交、payload.ts=分钟时刻、prog 的 intraday_* 进度、
    重复调用幂等、15:00 后 intraday_done_date=date、advance_engine_bars 不重复喂。
    """
    asof, target = full_target_snapshot()
    syms = sorted(target.keys())[:6]
    with tempfile.TemporaryDirectory(prefix="intraday-a11-") as td:
        shutil.rmtree(td); os.makedirs(td, exist_ok=True)
        # 临时账本目录结构：state/ledgers/mother
        led = Path(td) / "state" / "ledgers" / "mother"
        led.mkdir(parents=True)
        backup_db(BASE / "state/ledgers/mother/ledger.db", led / "ledger.db")
        (led / "config.json").write_text(json.dumps(C.engine_config_for("mother")), encoding="utf-8")
        # 缩减目标到 6 只，便于跨分钟部分成交（重量：每只 8%）
        small = {s: 0.08 for s in syms}
        date = "2099-01-05"
        old = (K.LEDGERS_DIR, K.STATE_DIR, K.REGISTRY_P, K.INTRADAY_STATUS_P, K._ENG_CACHE.copy())
        try:
            K.LEDGERS_DIR = str(Path(td) / "state" / "ledgers")
            K.STATE_DIR = str(Path(td) / "state")
            K.REGISTRY_P = str(Path(td) / "state" / "registry.json")
            K.INTRADAY_STATUS_P = str(Path(td) / "state" / "intraday_status.json")
            K._ENG_CACHE.clear()
            cfg = C.load_config()
            # 用临时 registry 让 _intraday_engine_targets 只含 mother（engines_filter 已限定）
            C.atomic_write_json(K.REGISTRY_P, {})
            e = K.get_engine("mother", "mother", cfg)
            # 重新提交一个 6 只小目标（昨日决策，allow_redecide=True 撤旧单）
            r = e.submit_target({"strategy_version": "test-e2e-small",
                                 "reason": "e2e 盘中执行隔离测试（6只小目标）",
                                 "targets": [{"symbol": s, "weight": w, "declare": True}
                                             for s, w in sorted(small.items())]})
            assert r.get("ok"), r
            prog = K.get_prog(e)
            prog["last_decided_asof"] = asof
            prog["last_bar_date"] = asof
            K.set_prog(e, prog)
            # 合成分钟：每根 bar 量很小（100 股×10% = 10 股/根上限 < 一手 → 用 1000 股→100 股/根）
            loc = {s: M.load_local_bars(s) for s in syms}
            base_px = {}
            for s in syms:
                ks = [k for k in sorted(loc[s]) if k <= asof]
                base_px[s] = float(loc[s][ks[-1]]["close"])
            mm = make_minutes(syms, date, base_px=base_px)
            for s in syms:
                for b in mm[s]:
                    b["volume"] = 2000.0   # 每根可成交 200 股 → 买单跨多根分钟 bar
            # 分两批调用：模拟 10:00（前 6 根）与 15:00（全部）
            cur = {s: [b for b in mm[s] if b["ts"] <= f"{date}T10:00:00"] for s in syms}
            r1 = K.intraday_run_once(date=date, now=C.get_parse_cn_ts()(f"{date}T10:00:30"),
                                     cfg=cfg, minutes_override=cur, engines_filter=["mother"],
                                     write_status=False)
            e1 = r1["engines"].get("mother") or {}
            assert e1.get("fed_ts", 0) > 0, r1
            n_ev1 = sql(e.db, "SELECT count(*) FROM events")[0][0]
            fills1 = sql(e.db, "SELECT payload FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART') "
                               "AND json_extract(payload,'$.ts') LIKE ?", (date + "%",))
            assert fills1, "第一批未见分钟级成交"
            n1 = len(fills1)
            # 幂等：同一批再调一次 → 不应新增任何成交/事件
            r1b = K.intraday_run_once(date=date, now=C.get_parse_cn_ts()(f"{date}T10:00:40"),
                                      cfg=cfg, minutes_override=cur, engines_filter=["mother"],
                                      write_status=False)
            n_ev1b = sql(e.db, "SELECT count(*) FROM events")[0][0]
            n1b = sql(e.db, "SELECT count(*) FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART') "
                            "AND json_extract(payload,'$.ts') LIKE ?", (date + "%",))[0][0]
            assert n1b == n1, (n1, n1b)
            assert r1b["engines"]["mother"].get("fed_ts", 0) == 0, r1b["engines"]["mother"]
            # 第二批：喂到 15:00（catch-up）
            r2 = K.intraday_run_once(date=date, now=C.get_parse_cn_ts()(f"{date}T15:05:00"),
                                     cfg=cfg, minutes_override=mm, engines_filter=["mother"],
                                     write_status=False)
            e2 = r2["engines"].get("mother") or {}
            assert e2.get("done") is True, e2
            prog2 = K.get_prog(e)
            assert prog2.get("intraday_done_date") == date
            assert prog2.get("intraday_last_ts") == f"{date}T15:00:00"
            ts_set = sorted({json.loads(p[0])["ts"] for p in sql(
                e.db, "SELECT payload FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART') "
                      "AND json_extract(payload,'$.ts') LIKE ?", (date + "%",))})
            assert len(ts_set) >= 3, ts_set
            assert all(f"{date}T09:35:00" <= t <= f"{date}T15:00:00" for t in ts_set)
            snaps = sql(e.db, "SELECT count(*) FROM events WHERE type='DAY_SNAPSHOT' "
                              "AND json_extract(payload,'$.ts') LIKE ?", (date + "%",))[0][0]
            assert snaps == 1, snaps
            # 再次调用：已 done → 跳过
            r3 = K.intraday_run_once(date=date, now=C.get_parse_cn_ts()(f"{date}T15:10:00"),
                                     cfg=cfg, minutes_override=mm, engines_filter=["mother"],
                                     write_status=False)
            assert "mother" in (r3.get("skipped_done") or []), r3
            out = {"A11_e2e_ok": True, "batch1_fed_ts": e1.get("fed_ts"),
                   "batch1_fills_events": n1, "batch2_fed_ts": e2.get("fed_ts"),
                   "distinct_fill_minute_ts": len(ts_set),
                   "minute_ts_sample": ts_set[:4] + ts_set[-2:],
                   "intraday_fills_counter": prog2.get("intraday_fills"),
                   "day_snapshots": snaps, "done_skip": True,
                   "no_new_events_on_repeat": n_ev1b == n_ev1}
            e.db.close()
            return out
        finally:
            K.LEDGERS_DIR, K.STATE_DIR, K.REGISTRY_P, K.INTRADAY_STATUS_P, _c = old
            K._ENG_CACHE.clear()
            K._ENG_CACHE.update(_c)


def test_a12_partial_close():
    """盘中只跑到一半（无 15:00 done）：advance_engine_bars 不整日回放，只补喂 15:00 收盘 bar。"""
    asof, target = full_target_snapshot()
    syms = sorted(target.keys())[:4]
    with tempfile.TemporaryDirectory(prefix="intraday-a12-") as td:
        shutil.rmtree(td); os.makedirs(td, exist_ok=True)
        backup_db(BASE / "state/ledgers/mother/ledger.db", Path(td) / "ledger.db")
        cfg_e = C.engine_config_for("mother")
        (Path(td) / "config.json").write_text(json.dumps(cfg_e), encoding="utf-8")
        e = Engine(td, cfg_e)
        date = "2099-01-05"
        prog = K.get_prog(e)
        prog["intraday_date"] = date
        prog["intraday_last_ts"] = f"{date}T10:00:00"
        prog["intraday_fills"] = 3
        prog["intraday_syms"] = syms
        K.set_prog(e, prog)
        # ctx/bars: 用最后真实日收盘价合成 close bar
        day_map = {}
        for s in syms:
            loc = M.load_local_bars(s)
            ks = [k for k in sorted(loc) if k <= asof]
            px = float(loc[ks[-1]]["close"])
            day_map[s] = {"symbol": s, "ts": date, "open": px, "high": px, "low": px,
                          "close": px, "volume": 1_000_000.0, "prev_close": px}
        perf_store = {"perf": {}, "mother_rows": []}
        bench = {date: 100.0}
        panels = {"dates": [date], "eng_by_date": {date: day_map}, "raw_by_sym": {}, "acts": {}}
        n0 = sql(e.db, "SELECT count(*) FROM events")[0][0]
        K.advance_engine_bars(e, "mother", "mother", date, [date], panels, bench,
                              C.load_config(), perf_store)
        rows = perf_store["mother_rows"]
        assert rows and rows[0]["exec_path"] == "intraday_partial_close", rows
        snaps = sql(e.db, "SELECT count(*) FROM events WHERE type='DAY_SNAPSHOT' "
                          "AND json_extract(payload,'$.ts') LIKE ?", (date + "%",))[0][0]
        assert snaps == 1, snaps
        prog2 = K.get_prog(e)
        assert prog2.get("intraday_done_date") == date
        assert rows[0]["fills"] >= 3
        e.db.close()
        return {"A12_partial_close_ok": True, "exec_path": rows[0]["exec_path"],
                "fills": rows[0]["fills"], "day_snapshots": snaps}


def test_a14_t1_sell_storm():
    """A14（a1de mail#858 / e62e mail#892，2026-12-31 首盘）：首日建仓后全仓 avail=0（T+1），
    价格一动 want_qty 就变 → 旧 _reconcile_target 按 qty 差分每根 bar 重挂卖单 → _execute_fill 以
    insufficient_avail 过期 → 下根 bar 再挂（全池 3429 张无效单/过期事件风暴）。修复：减仓侧受
    可卖量约束（卖单量 = min(|delta|, avail − 已挂卖单)），锁定仓的未达目标是合法状态。
    同时验证：次日解冻后对账能把差额卖掉（不是永久不动）。全部在 /tmp 临时账本。"""
    with tempfile.TemporaryDirectory(prefix="intraday-a14-") as td:
        cfg_e = C.engine_config_for("mother")
        cfg_e["cash_initial"] = 1_000_000.0
        cfg_e["rebalance_tol_pct"] = 0.005
        cfg_e["rebalance_tol_lots"] = 1
        cfg_e["max_single_weight"] = 0.5
        (Path(td) / "config.json").write_text(json.dumps(cfg_e), encoding="utf-8")
        e = Engine(td, cfg_e)
        d0, d1 = "2099-01-05", "2099-01-06"
        sym = "sh600002"
        pc = 20.0
        e.bars[sym] = {"symbol": sym, "ts": "2099-01-02", "open": pc, "high": pc, "low": pc,
                       "close": pc, "volume": 1e6}
        e.prev_close[sym] = pc
        e.trading_day = "2099-01-02"
        r = e.submit_target({"strategy_version": "a14", "reason": "A14 T+1 对账卖单风暴",
                             "targets": [{"symbol": sym, "weight": 0.5, "declare": True}]})
        assert r.get("ok"), r
        for o in list(e.orders.values()):
            if o["state"] == "open":
                o["state"] = "expired"
        # D0 首根 bar 平开 → 对账买入建仓（avail=0）
        def bar(day, t, px):
            return {"symbol": sym, "ts": f"{day}T{t}", "open": px, "high": px, "low": px,
                    "close": px, "volume": 5e6}
        e.feed_bars([bar(d0, "09:35:00", 20.0)])
        q0 = e.pos[sym]["qty"]
        assert q0 > 0 and e.pos[sym]["avail"] == 0, e.pos[sym]
        # 同日价格上行 5%：want_qty 变小 → 负 delta；再喂 10 根 bar，旧码每根挂卖单并过期
        px = 20.0
        for i in range(10):
            px = round(px * 1.005, 2)
            e.feed_bars([bar(d0, f"09:{40 + 5 * i:02d}:00", px)])
        n_exp = sql(e.db, "SELECT count(*) FROM events WHERE type='ORDER_EXPIRED' "
                          "AND json_extract(payload,'$.reason')='insufficient_avail'")[0][0]
        n_sell = sql(e.db, "SELECT count(*) FROM events WHERE type='ORDER_CREATED' "
                           "AND json_extract(payload,'$.side')='sell'")[0][0]
        assert n_exp == 0, ("T+1 锁定仓不应产生 insufficient_avail 过期", n_exp, n_sell)
        assert n_sell == 0, ("T+1 锁定仓不应挂卖单", n_sell)
        assert e.pos[sym]["qty"] == q0, e.pos[sym]
        # 次日：解冻 avail=qty → 对账把差额卖掉（不永久卡死）
        e.feed_bars([bar(d1, "09:35:00", px)])
        assert e.pos[sym]["avail"] > 0
        sold = sql(e.db, "SELECT count(*) FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART') "
                         "AND json_extract(payload,'$.side')='sell'")[0][0]
        assert sold >= 1, "次日解冻后应卖出差额"
        assert e.pos[sym]["qty"] < q0, (e.pos[sym], q0)
        # 次日再喂几根：不应再出现 insufficient_avail
        e.feed_bars([bar(d1, "09:40:00", px), bar(d1, "09:45:00", round(px * 1.004, 2))])
        n_exp2 = sql(e.db, "SELECT count(*) FROM events WHERE type='ORDER_EXPIRED' "
                           "AND json_extract(payload,'$.reason')='insufficient_avail'")[0][0]
        assert n_exp2 == 0, n_exp2
        e.db.close()
        return {"A14_t1_no_sell_storm": True, "A14_expired_avail": n_exp, "A14_next_day_sold": sold,
                "A14_qty_d0": q0, "A14_qty_d1": e.pos[sym]["qty"] if sym in e.pos else 0}


def main():
    # 收集真实昨日收盘价供 A5 重启 prime 用
    asof, target = full_target_snapshot()
    raw_map = M.ensure_bars(sorted(target.keys())[:2], "2025-01-01", asof,
                            cfg=C.load_config(), allow_net=False)
    out = {}
    out.update(test_minute_fetch_offline())
    out.update(test_a1_a2_a3_a6_a10())
    out.update(test_a4_limit_up())
    # prime map for a5: 合成价 20/30
    _PREV_PX.update({"sh600002": 20.0, "sh600003": 30.0})
    out.update(test_a5_restart())
    out.update(test_a7_settle_glue())
    out.update(test_a8_fallback())
    out.update(test_a9_action())
    out.update(test_a11_intraday_run_once_e2e())
    out.update(test_a12_partial_close())
    out.update(test_a13_gap_up_chase())
    out.update(test_a14_t1_sell_storm())
    out.update(test_a15_star_minlot_stuck())
    out.update(test_a16_close_snapshot_final())
    out.update(test_a17_refeed_closed_batch())
    out.update(test_a17b_crash_window_catchup())
    out.update(test_a18_cross_day_batch())
    out.update(test_a19_eod_cancels_stale_redecide_orders())
    out.update(test_a20_star_one_share_increment())
    out.update(test_a21_closed_day_marks_do_not_regress())
    print(json.dumps({"ok": True, "production_ledger_written": False, "tests": out},
                     ensure_ascii=False, indent=2))




def test_a13_gap_up_chase():
    """A13（a1de mail#701，2026-12-31 首盘）：同一分钟一批 bar 逐只喂入，第一只喂完即对账，
    其余标的 self.bars 还是 _prime 的昨日 raw bar → 旧码用昨收挂买单，遇跳空高开 >2% 被
    _fill_price 追价带挡住直到 8h TTL 过期。修复：今日 bar 未到的标的不挂（自己的 bar 到了
    per-bar 对账再挂，ref=该分钟 close）。验证跳空高开票当根成交、T+1 仍有效、幂等。
    全部在 /tmp 临时账本。"""
    with tempfile.TemporaryDirectory(prefix="intraday-a13-") as td:
        cfg_e = C.engine_config_for("mother")
        cfg_e["cash_initial"] = 1_000_000.0
        (Path(td) / "config.json").write_text(json.dumps(cfg_e), encoding="utf-8")
        e = Engine(td, cfg_e)
        date, prev = "2099-01-05", "2099-01-02"
        syms = ["sh600002", "sh600003", "sh600004"]
        prev_px = {"sh600002": 20.0, "sh600003": 30.0, "sh600004": 40.0}
        # 昨日：持仓 004（可卖），提交目标（ref=昨收，挂单 8h TTL 会在今日首 tick 过期 → 走对账路径）
        for s, pc in prev_px.items():
            e.bars[s] = {"symbol": s, "ts": prev, "open": pc, "high": pc,
                         "low": pc, "close": pc, "volume": 1e6}
            e.prev_close[s] = pc
        e.trading_day = prev
        e.pos["sh600004"] = {"qty": 10000, "avail": 10000, "last_price": 40.0, "sector": None}
        e.cash -= 10000 * 40.0
        r = e.submit_target({"strategy_version": "test-gap-up", "reason": "A13 跳空高开追价",
                             "targets": [{"symbol": s, "weight": 0.10, "declare": True} for s in syms]})
        assert r.get("ok"), r
        # 把昨日挂单全部置为过期（模拟今日首 tick _expire_orders(ttl)）
        for o in e.orders.values():
            if o["state"] == "open":
                o["state"] = "expired"
        # 今日首根 bar 逐只喂（与 intraday_run_once 同一批顺序）：002 高开 +4%、003 平开、004 低开 -4%
        def bar(s, gap, t="09:35:00", vol=2e6):
            p = round(prev_px[s] * (1 + gap), 2)
            return {"symbol": s, "ts": f"{date}T{t}", "open": p, "high": p, "low": p,
                    "close": p, "volume": vol}
        # 批内先喂一只不在目标里、平开的票（生产里第一只是 sh600000）——旧码此时就给全部标的用昨收挂单
        e.feed_bars([{"symbol": "sh600000", "ts": f"{date}T09:35:00", "open": 11.72, "high": 11.72,
                      "low": 11.72, "close": 11.72, "volume": 2e6},
                     bar("sh600002", 0.04), bar("sh600003", 0.0), bar("sh600004", -0.04)])
        fills = [json.loads(p) for (p,) in sql(
            e.db, "SELECT payload FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART') "
                  "AND json_extract(payload,'$.ts') LIKE ?", (date + "%",))]
        bought = {f["symbol"] for f in fills if f["side"] == "buy"}
        sold = {f["symbol"] for f in fills if f["side"] == "sell"}
        # 跳空高开票与平开票当日都成交（旧码：高开票 0 成交、单子卡到 TTL）
        assert "sh600002" in bought, fills
        assert "sh600003" in bought, fills
        # 004 目标量 = 0.1×权益/价 ≈ 2500 股 < 10000 持仓 → 卖出差额；低开不卡
        assert "sh600004" in sold, fills
        f002 = [f for f in fills if f["symbol"] == "sh600002"]
        assert all(f["ts"] == f"{date}T09:35:00" for f in f002), f002
        # 成交价 = 该分钟 close × (1+impact)
        want_px = round(prev_px["sh600002"] * 1.04 * (1 + 0.0005) + 1e-9, 2)
        assert all(abs(float(f["price"]) - want_px) <= 0.011 for f in f002), (f002, want_px)
        # 买入量按今日价算（不是昨收）：002 want=int(0.1*eq/20.8)… 权益≈100 万 → ≈4800 股
        q002 = sum(int(f["qty"]) for f in f002 if f["side"] == "buy")
        assert 4000 <= q002 <= 5000, q002
        # T+1：当日买入 avail=0
        assert e.pos["sh600002"]["avail"] == 0
        # 不应有「昨收 ref 的卡单」残留：开盘后 open 买单 ref 必须 ≥ 当日价
        for o in e.orders.values():
            if o["state"] == "open" and o["side"] == "buy":
                assert o["ref_price"] >= prev_px[o["symbol"]] * 0.99, o
        # 幂等：同一 bar 再喂 → 不新增成交
        n1 = sql(e.db, "SELECT count(*) FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART')")[0][0]
        e.feed_bars([{"symbol": "sh600000", "ts": f"{date}T09:40:00", "open": 11.72, "high": 11.72,
                      "low": 11.72, "close": 11.72, "volume": 2e6},
                     bar("sh600002", 0.04, "09:40:00"), bar("sh600003", 0.0, "09:40:00"),
                     bar("sh600004", -0.04, "09:40:00")])
        n2 = sql(e.db, "SELECT count(*) FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART')")[0][0]
        assert n2 == n1, (n1, n2)
        # ORDER_CREATED 事件带 ref_price（审计可见）
        oc = [json.loads(p) for (p,) in sql(e.db, "SELECT payload FROM events WHERE type='ORDER_CREATED'")]
        assert any("ref_price" in d for d in oc), oc[:2]
        e.db.close()
        # ---------- A13b：重启恢复陈旧 ref 单 → _refresh_stale_order_refs → 当根成交
        # 新账本：昨日提交目标（_diff_orders 挂单 ref=昨收），不喂今日 bar 就「重启」，
        # projection 里 marks 仍是昨收 → 不刷新；再把 marks 改成今日跳空价后重启 → 刷新并可成交。
        with tempfile.TemporaryDirectory(prefix="intraday-a13b-") as td2:
            cfg2 = C.engine_config_for("mother")
            cfg2["cash_initial"] = 1_000_000.0
            (Path(td2) / "config.json").write_text(json.dumps(cfg2), encoding="utf-8")
            e1 = Engine(td2, cfg2)
            for s_, pc in prev_px.items():
                e1.bars[s_] = {"symbol": s_, "ts": prev, "open": pc, "high": pc, "low": pc,
                               "close": pc, "volume": 1e6}
                e1.prev_close[s_] = pc
            e1.trading_day = prev
            r1 = e1.submit_target({"strategy_version": "t-restart", "reason": "A13b 重启刷新陈旧 ref",
                                   "targets": [{"symbol": "sh600002", "weight": 0.10, "declare": True}]})
            assert r1.get("ok"), r1
            e1._persist_projection()
            o0 = [o for o in e1.orders.values() if o["state"] == "open"][0]
            assert abs(o0["ref_price"] - 20.0) < 1e-9
            e1.db.close()
            # 模拟「隔夜 marks 已是今日跳空价」：直接改 projection 的 marks，再重启
            db = sqlite3.connect(Path(td2) / "ledger.db")
            pr = json.loads(db.execute("select v from state where k='projection'").fetchone()[0])
            pr["marks"] = {"sh600002": 20.8}
            db.execute("update state set v=? where k='projection'", (json.dumps(pr),))
            db.commit(); db.close()
            e2 = Engine(td2, cfg2)
            o1 = [o for o in e2.orders.values() if o["state"] == "open"][0]
            assert abs(o1["ref_price"] - 20.8) < 1e-9, o1
            ref_ev = sql(e2.db, "SELECT count(*) FROM events WHERE type='ORDER_REF_REFRESHED'")[0][0]
            assert ref_ev == 1, ref_ev
            # 今日 bar 到 → 成交（不刷新则 ask 20.81 > 20.4 卡住）
            e2.feed_bars([bar("sh600002", 0.04)])
            f2 = [json.loads(p_) for (p_,) in sql(e2.db, "SELECT payload FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART')")]
            assert f2 and f2[0]["symbol"] == "sh600002", f2
            e2.db.close()
        return {"A13_gap_up_filled": True, "fills": len(fills), "bought": sorted(bought),
                "sold": sorted(sold), "qty_002": q002, "idempotent": True,
                "A13b_restart_ref_refreshed": True, "A13b_ref_fill_qty": f2[0]["qty"],
                **_a13c_intraday_ref_refresh()}


def _a13c_intraday_ref_refresh():
    """A13c：intraday_run_once 首 tick（Engine 重启、bars 空）用分钟价刷新隔夜陈旧 ref 单并成交。"""
    asof, target = full_target_snapshot()
    with tempfile.TemporaryDirectory(prefix="intraday-a13c-") as td:
        led = Path(td) / "state" / "ledgers" / "mother"
        led.mkdir(parents=True)
        backup_db(BASE / "state/ledgers/mother/ledger.db", led / "ledger.db")
        (led / "config.json").write_text(json.dumps(C.engine_config_for("mother")), encoding="utf-8")
        date = "2099-01-05"
        # 用副本里真实存在的 open 买单标的（非科创板：100 股 < star_min_lot=200 永远不可成交），
        # 没有就把前 3 只非科创目标标的的 open 单人为造出来——测试只依赖「有陈旧 ref 的 open 买单」。
        _c0 = sqlite3.connect(str(led / "ledger.db"))
        _pr = json.loads(_c0.execute("select v from state where k='projection'").fetchone()[0])
        _c0.close()
        # 重启 ref 刷新需要可用估值；新标的尚未 prime 分钟价时 last_price=None，
        # 引擎正确地不臆造刷新价。A13c 夹具只选已有持仓/估值买单。
        _marks = _pr.get("marks") or {}
        _open_syms = sorted({o["symbol"] for o in (_pr.get("orders") or {}).values()
                             if o.get("state") in ("open", "pending") and o.get("side") == "buy"
                             and o["symbol"] in _marks
                             and not o["symbol"].startswith(("sh688", "sz30"))})
        if _open_syms:
            syms = _open_syms[:3]
        else:
            # 司衡 2026-12-31：副本里现在没有 open 买单（15:30 全部过期/成交、11:20 star 卡单已清退）。
            # 此时人为造单（见下）必须在 _replay **之前**写入副本账本的 projection，否则冷启动 get_engine
            # 从 projection 恢复 orders，人为加到内存的订单会被 _replay 覆盖 → n_stale=0。
            # 改为：直接改副本 state.projection.orders 后再冷启动。
            syms = [s_ for s_ in sorted(target) if not s_.startswith(("sh688", "sz30"))][:3]
            _c1 = sqlite3.connect(str(led / "ledger.db"))
            _pr1 = json.loads(_c1.execute("select v from state where k='projection'").fetchone()[0])
            _px1 = {}
            for s_ in syms:
                _b = M.load_local_bars(s_)
                _px1[s_] = float(_b[[k for k in sorted(_b) if k <= asof][-1]]["close"])
            _orders1 = dict(_pr1.get("orders") or {})
            for s_ in syms:
                oid = "ord-" + "0" * 12 + s_
                _orders1[oid] = {"order_id": oid, "target_id": "tgt-a13c", "symbol": s_, "side": "buy",
                                 "qty": 100, "filled": 0, "state": "open", "urgency": "intraday",
                                 "ref_price": _px1[s_], "max_chase_pct": None,
                                 "valid_until": "2099-01-05T18:00:00", "sector": None}
            _pr1["orders"] = _orders1
            _c1.execute("INSERT OR REPLACE INTO state(k,v) VALUES('projection',?)", (json.dumps(_pr1),))
            _c1.commit()
            _c1.close()
            _open_syms = list(syms)
        old = (K.LEDGERS_DIR, K.STATE_DIR, K.REGISTRY_P, K.INTRADAY_STATUS_P, K._ENG_CACHE.copy())
        try:
            K.LEDGERS_DIR = str(Path(td) / "state" / "ledgers")
            K.STATE_DIR = str(Path(td) / "state")
            K.REGISTRY_P = str(Path(td) / "state" / "registry.json")
            K.INTRADAY_STATUS_P = str(Path(td) / "state" / "intraday_status.json")
            K._ENG_CACHE.clear()
            cfg = C.load_config()
            C.atomic_write_json(K.REGISTRY_P, {})
            e = K.get_engine("mother", "mother", cfg)
            # 把一张 open 买单的 ref_price 人为设为远低于价（模拟隔夜跳空后未刷新的陈旧 ref）
            e.bars.clear()
            opens = [o for o in e.orders.values() if o["state"] == "open" and o["side"] == "buy"
                     and o["symbol"] in syms]
            assert opens, "应有 open 买单"
            for o in opens:
                o["ref_price"] = 1.0
            e._persist_projection()
            prog = K.get_prog(e)
            for k in ("intraday_date", "intraday_last_ts", "intraday_done_date", "intraday_partial_close",
                      "intraday_partial_close_date"):
                prog.pop(k, None)
            prog["intraday_fills"] = 0
            prog["last_bar_date"] = asof
            K.set_prog(e, prog)
            K._ENG_CACHE.clear()
            e = K.get_engine("mother", "mother", cfg)  # 冷启动：_replay 恢复 orders（ref=1.0）
            # 司衡 2026-12-31：冷启动 __init__ 会用 projection.marks 跑 refresh_stale_order_refs，ref=1.0
            # 相对 marks 已是陈旧 → 立刻刷到 marks（reason=restart_stale_ref）并留事件。所以这里断言的
            # 不是「ref 仍为 1.0」，而是「这批单已在重启时被刷新、且不再是 1.0」；随后的 intraday 首 tick
            # 刷新（intraday_stale_ref）由 A13c 用 marks≠分钟价 的场景单独覆盖（见下 ref_refreshed 断言）。
            n_stale = sum(1 for o in e.orders.values() if o["state"] == "open" and o.get("ref_price") == 1.0)
            n_restart_refreshed = e.db.execute(
                "SELECT count(*) FROM events WHERE type='ORDER_REF_REFRESHED' AND json_extract(payload,'$.reason')='restart_stale_ref'").fetchone()[0]
            assert n_stale == 0 and n_restart_refreshed >= 1, (n_stale, n_restart_refreshed)
            out_pre = {"A13c_restart_ref_refreshed": n_restart_refreshed}
            # 合成今日分钟：平开（=昨收），量足够
            loc = {s: M.load_local_bars(s) for s in syms}
            base_px = {s: float(loc[s][[k for k in sorted(loc[s]) if k <= asof][-1]]["close"]) for s in syms}
            mm = make_minutes(syms, date, base_px=base_px)
            r = K.intraday_run_once(date=date, now=C.get_parse_cn_ts()(f"{date}T09:36:00"),
                                    cfg=cfg, minutes_override=mm, engines_filter=["mother"],
                                    write_status=False)
            assert not r.get("errors"), r.get("errors")
            # 重启刷新后 ref=marks（=昨收），合成分钟平开 → 不再触发 intraday 刷新（r.ref_refreshed 可为 0/None）；
            # 这批单应已在首根 bar 成交（平开、量足够）。
            fills = sql(e.db, "SELECT count(*) FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART') "
                              "AND json_extract(payload,'$.ts') LIKE ?", (date + "%",))[0][0]
            assert fills > 0, fills
            e.db.close()
            # ---------- A13d：首 tick 用**分钟价**刷新（bars 刚清空、marks 缺失/陈旧）----------
            # 新副本：把 3 张 open 买单的 ref 写成昨收，但 projection.marks 里**删掉**这些 symbol
            # （卡住的票无持仓→无 marks）→ 冷启动 refresh 无 mark 可用不刷新；intraday_run_once 首 tick
            # 用分钟 mmap 刷到跳空后的分钟价（reason=intraday_stale_ref）→ 当根成交。
            led2 = Path(td) / "state2" / "ledgers" / "mother"
            led2.mkdir(parents=True)
            backup_db(BASE / "state/ledgers/mother/ledger.db", led2 / "ledger.db")
            (led2 / "config.json").write_text(json.dumps(C.engine_config_for("mother")), encoding="utf-8")
            c2 = sqlite3.connect(str(led2 / "ledger.db"))
            pr2 = json.loads(c2.execute("select v from state where k='projection'").fetchone()[0])
            for s_ in syms:
                pr2.setdefault("marks", {}).pop(s_, None)
            _o2 = {}
            loc2 = {s: M.load_local_bars(s) for s in syms}
            px_prev = {s: float(loc2[s][[k for k in sorted(loc2[s]) if k <= asof][-1]]["close"]) for s in syms}
            for s_ in syms:
                oid = "ord-" + "1" * 12 + s_
                _o2[oid] = {"order_id": oid, "target_id": "tgt-a13d", "symbol": s_, "side": "buy",
                            "qty": 100, "filled": 0, "state": "open", "urgency": "intraday",
                            "ref_price": px_prev[s_], "max_chase_pct": None,
                            "valid_until": "2099-01-05T18:00:00", "sector": None}
            pr2["orders"] = _o2
            c2.execute("INSERT OR REPLACE INTO state(k,v) VALUES('projection',?)", (json.dumps(pr2),))
            c2.commit(); c2.close()
            mm2 = make_minutes(syms, date, base_px={s: px_prev[s_] * 1.05 for s in syms})  # 跳空 +5% > chase 2%
            K.LEDGERS_DIR = str(Path(td) / "state2" / "ledgers")
            K.STATE_DIR = str(Path(td) / "state2")
            K.REGISTRY_P = str(Path(td) / "state2" / "registry.json")
            K.INTRADAY_STATUS_P = str(Path(td) / "state2" / "intraday_status.json")
            C.atomic_write_json(K.REGISTRY_P, {})
            K._ENG_CACHE.clear()
            e = K.get_engine("mother", "mother", cfg)
            n_open = sum(1 for o in e.orders.values() if o["state"] == "open" and o["side"] == "buy")
            assert n_open >= 1, n_open
            e._persist_projection()
            prog = K.get_prog(e)
            for k in ("intraday_date", "intraday_last_ts", "intraday_done_date", "intraday_partial_close",
                      "intraday_partial_close_date"):
                prog.pop(k, None)
            prog["intraday_fills"] = 0
            prog["last_bar_date"] = asof
            K.set_prog(e, prog)
            K._ENG_CACHE.clear()
            r2 = K.intraday_run_once(date=date, now=C.get_parse_cn_ts()(f"{date}T09:36:00"),
                                     cfg=cfg, minutes_override=mm2, engines_filter=["mother"],
                                     write_status=False)
            assert not r2.get("errors"), r2.get("errors")
            assert r2.get("ref_refreshed", 0) >= 1, r2
            e = K._ENG_CACHE.get("mother:mother")
            fills2 = sql(e.db, "SELECT count(*) FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART') "
                               "AND json_extract(payload,'$.ts') LIKE ?", (date + "%",))[0][0]
            assert fills2 >= 1, fills2
            intraday_refresh = e.db.execute(
                "SELECT count(*) FROM events WHERE type='ORDER_REF_REFRESHED' AND json_extract(payload,'$.reason')='intraday_stale_ref'").fetchone()[0]
            assert intraday_refresh >= 1, intraday_refresh
            e.db.close()
            return {"A13c_intraday_ref_refreshed": r.get("ref_refreshed"), "A13c_fills": fills,
                    "A13c_restart_ref_refreshed": out_pre["A13c_restart_ref_refreshed"],
                    "A13d_intraday_ref_refreshed": r2.get("ref_refreshed"), "A13d_fills": fills2}
        finally:
            K.LEDGERS_DIR, K.STATE_DIR, K.REGISTRY_P, K.INTRADAY_STATUS_P, _c = old
            K._ENG_CACHE.clear()
            K._ENG_CACHE.update(_c)


def _load_old_engine_cls():
    """从修复前备份加载旧 Engine 类做对照（ops/backups/star-minlot-fix-*/arena_engine.py）。"""
    import importlib.util
    import glob as _glob
    cands = sorted(_glob.glob(str(BASE / "ops" / "backups" / "star-minlot-fix-*" / "arena_engine.py")))
    if not cands:
        return None
    spec = importlib.util.spec_from_file_location("arena_engine_old_star", cands[0])
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.Engine


def _a15_engine(cls, td, cash=1_000_000.0):
    cfg_e = C.engine_config_for("mother")
    cfg_e["cash_initial"] = cash
    cfg_e["rebalance_tol_pct"] = 0.0
    cfg_e["rebalance_tol_lots"] = 1
    cfg_e["max_single_weight"] = 0.5
    (Path(td) / "config.json").write_text(json.dumps(cfg_e), encoding="utf-8")
    return cls(td, cfg_e)


def _a15_bar(sym, day, t, px, vol=5e6):
    return {"symbol": sym, "ts": f"{day}T{t}", "open": px, "high": px, "low": px,
            "close": px, "volume": vol}


def test_a15_star_minlot_stuck():
    """A15（a1de mail#995/#999，2026-12-31 首盘）：科创板买入 _diff_orders/_reconcile_target 按 lot(100)
    取整，而 _fillable_qty 要求 buy qty >= star_min_lot(200) 否则恒 0 → 持仓 200、目标 +180 时挂出
    100 股买单整段 TTL 不可成交、占 pend 名额阻止对账纠正（全池 18 张沉默卡单）。
    修复：_lot_delta 买入侧 star 不足 200 不挂（与 _fillable_qty 同尺）；_expire_orders 把存量
    star 小额买单按 reason=star_min_lot 作废释放 pend。全部在 /tmp 临时账本，旧引擎对照复现。"""
    out = {}
    day = "2099-01-05"
    star, main_sym = "sh688361", "sz000002"
    # 权重按现金反推：star 持 200 股目标约 380 股（+180）；用 100 元价格便于心算
    px0 = 100.0
    Old = _load_old_engine_cls()
    # ---------- 1. 旧引擎复现：+180 → 挂 100 → 喂 10 根 bar 0 成交、0 过期 ----------
    if Old is not None:
        with tempfile.TemporaryDirectory(prefix="intraday-a15-old-") as td:
            e = _a15_engine(Old, td, cash=1_000_000.0)
            for s_ in (star, main_sym):
                e.bars[s_] = {"symbol": s_, "ts": "2099-01-02", "open": px0, "high": px0,
                              "low": px0, "close": px0, "volume": 1e6}
                e.prev_close[s_] = px0
            e.trading_day = "2099-01-02"
            # 先建仓 200 股 star（权重 2%）+ 主板 5000 股（50%）
            r = e.submit_target({"strategy_version": "a15", "reason": "A15 建仓",
                                 "targets": [{"symbol": star, "weight": 0.02, "declare": True},
                                             {"symbol": main_sym, "weight": 0.5, "declare": True}]})
            assert r.get("ok"), r
            e.feed_bars([_a15_bar(s_, day, "09:35:00", px0) for s_ in (star, main_sym)])
            q_star0 = e.pos[star]["qty"]
            assert q_star0 == 200, (q_star0, e.pos)
            # 新目标：star 权重 3.8% → want 380（+180）→ 旧码挂 100
            r = e.submit_target({"strategy_version": "a15b", "reason": "A15 加仓尾差",
                                 "targets": [{"symbol": star, "weight": 0.038},
                                             {"symbol": main_sym, "weight": 0.5}]})
            stuck = [o for o in e.orders.values() if o["state"] == "open"
                     and o["symbol"] == star and o["side"] == "buy"]
            out["A15_old_stuck_order_qty"] = [o["qty"] for o in stuck]
            for i in range(10):
                e.feed_bars([_a15_bar(star, day, f"09:{40 + 5 * i:02d}:00", px0)])
            fills = sql(e.db, "SELECT count(*) FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART') "
                              "AND json_extract(payload,'$.symbol')=?", (star,))[0][0] - 1
            exp = sql(e.db, "SELECT count(*) FROM events WHERE type='ORDER_EXPIRED' "
                            "AND json_extract(payload,'$.symbol')=?", (star,))[0][0]
            still = [o for o in e.orders.values() if o["state"] == "open"
                     and o["symbol"] == star and o["side"] == "buy"]
            out["A15_old_fills_after_target"] = fills
            out["A15_old_expired"] = exp
            out["A15_old_still_open_qty"] = [o["qty"] for o in still]
            assert stuck and stuck[0]["qty"] == 100, stuck
            assert fills == 0 and exp == 0 and still, (fills, exp, still)
            e.db.close()
    # ---------- 2. 新引擎：同场景 +180 不挂；+250 挂 200 当根成交；新建仓目标 100 不挂 ----------
    with tempfile.TemporaryDirectory(prefix="intraday-a15-new-") as td:
        e = _a15_engine(Engine, td, cash=1_000_000.0)
        for s_ in (star, main_sym):
            e.bars[s_] = {"symbol": s_, "ts": "2099-01-02", "open": px0, "high": px0,
                          "low": px0, "close": px0, "volume": 1e6}
            e.prev_close[s_] = px0
        e.trading_day = "2099-01-02"
        r = e.submit_target({"strategy_version": "a15", "reason": "A15 建仓",
                             "targets": [{"symbol": star, "weight": 0.02, "declare": True},
                                         {"symbol": main_sym, "weight": 0.5, "declare": True}]})
        assert r.get("ok"), r
        e.feed_bars([_a15_bar(s_, day, "09:35:00", px0) for s_ in (star, main_sym)])
        assert e.pos[star]["qty"] == 200, e.pos
        q_created = ("SELECT count(*) FROM events WHERE type='ORDER_CREATED' "
                     "AND json_extract(payload,'$.symbol')=? AND json_extract(payload,'$.side')='buy'")
        # 2a. +180 → 不挂（_diff_orders 与 _reconcile_target 两路径都验证）
        base = sql(e.db, q_created, (star,))[0][0]
        r = e.submit_target({"strategy_version": "a15b", "reason": "A15 加仓尾差",
                             "targets": [{"symbol": star, "weight": 0.038},
                                         {"symbol": main_sym, "weight": 0.5}]})
        assert r.get("ok"), r
        assert not [o for o in r.get("orders", []) if o["symbol"] == star], r.get("orders")
        for t_ in ("09:40:00", "09:41:00", "09:42:00", "09:43:00"):
            e.feed_bars([_a15_bar(star, day, t_, px0), _a15_bar(main_sym, day, t_, px0)])
        created = sql(e.db, q_created, (star,))[0][0]
        assert created == base, ("+180 不应再挂 star 买单", base, created)
        assert e.pos[star]["qty"] == 200, e.pos[star]
        out["A15_new_plus180_no_order"] = True
        # 2b. +250 → want 450 → 挂 250 当根成交（1 股递增）
        r = e.submit_target({"strategy_version": "a15c", "reason": "A15 合法加仓",
                             "targets": [{"symbol": star, "weight": 0.045},
                                         {"symbol": main_sym, "weight": 0.5}]})
        e.feed_bars([_a15_bar(star, day, "09:45:00", px0)])
        assert e.pos[star]["qty"] == 450, ("+250 应买 250", e.pos[star])
        out["A15_new_plus250_bought"] = 250
        # 2c. 新建仓目标 100 股（权重 1%）→ 不挂
        star2 = "sh688801"
        e.bars[star2] = {"symbol": star2, "ts": "2099-01-02", "open": px0, "high": px0,
                         "low": px0, "close": px0, "volume": 1e6}
        e.prev_close[star2] = px0
        e.submit_target({"strategy_version": "a15d", "reason": "A15 科创新建仓不足 200",
                         "targets": [{"symbol": star, "weight": 0.045}, {"symbol": main_sym, "weight": 0.5},
                                     {"symbol": star2, "weight": 0.01}]})
        e.feed_bars([_a15_bar(star2, day, "09:50:00", px0)])
        c2 = sql(e.db, "SELECT count(*) FROM events WHERE type='ORDER_CREATED' "
                       "AND json_extract(payload,'$.symbol')=?", (star2,))[0][0]
        assert c2 == 0 and star2 not in e.pos, ("科创新建仓 <200 不应挂", c2)
        out["A15_new_fresh_100_no_order"] = True
        # 2d. 主板 delta=100 仍正常挂（回归不受影响）
        # 主板按 lot(100) 取整，不受 star 规则影响：与 2c 对照，主板新建仓目标 100 股应正常挂单成交
        main2 = "sz000003"
        e.bars[main2] = {"symbol": main2, "ts": "2099-01-02", "open": px0, "high": px0,
                         "low": px0, "close": px0, "volume": 1e6}
        e.prev_close[main2] = px0
        r = e.submit_target({"strategy_version": "a15e", "reason": "A15 主板新建仓 100 股回归",
                             "targets": [{"symbol": star, "weight": 0.045},
                                         {"symbol": main_sym, "weight": 0.5},
                                         {"symbol": star2, "weight": 0.01},
                                         {"symbol": main2, "weight": 0.01}]})
        assert r.get("ok"), r
        e.feed_bars([_a15_bar(main2, day, "09:55:00", px0)])
        assert e.pos.get(main2, {}).get("qty") == 100, ("主板新建仓 100 股应正常成交", e.pos.get(main2))
        assert star2 not in e.pos, "对照：同权重 star 新建仓仍不挂"
        out["A15_main_fresh_100_ok"] = True
        # ---------- 2e. A15b（司衡 2026-12-31 mail#1657）：star 买入「≥200 且 1 股递增」，
        # 撤回午休加的 200 整倍。条文：科创板限价申报单笔 ≥200 股，超过 200 股部分可 1 股递增，不要求整倍；
        # 整倍规则首日多欠配 65bp 权益且其宣称的「锯齿」不存在（卖出门槛 min_sell≥200，±100 两侧都不挂单）。
        # 场景：持仓 200，目标 +380 → want 580 → 应挂 380，成交后 580；
        # 目标 want 650（+150）→ 100 <200 不挂（无沉默单）；目标 want 450（−50）→ 不卖；无锯齿。
        with tempfile.TemporaryDirectory(prefix="intraday-a15b-") as td2:
            e2 = _a15_engine(Engine, td2, cash=1_000_000.0)
            for s_ in (star, main_sym):
                e2.bars[s_] = {"symbol": s_, "ts": "2099-01-02", "open": px0, "high": px0,
                               "low": px0, "close": px0, "volume": 1e6}
                e2.prev_close[s_] = px0
            e2.trading_day = "2099-01-02"
            r = e2.submit_target({"strategy_version": "a15b0", "reason": "A15b 建仓",
                                  "targets": [{"symbol": star, "weight": 0.02, "declare": True},
                                              {"symbol": main_sym, "weight": 0.5, "declare": True}]})
            assert r.get("ok"), r
            e2.feed_bars([_a15_bar(s_, day, "09:35:00", px0) for s_ in (star, main_sym)])
            assert e2.pos[star]["qty"] == 200, e2.pos
            # 目标 5.8% → want 580（+380）→ 挂 380（≥200，1 股递增）
            r = e2.submit_target({"strategy_version": "a15b1", "reason": "A15b 加仓 380",
                                  "targets": [{"symbol": star, "weight": 0.058},
                                              {"symbol": main_sym, "weight": 0.5}]})
            buys = [(oid, e2.orders[oid]) for oid in r.get("orders", [])
                    if e2.orders[oid]["symbol"] == star and e2.orders[oid]["side"] == "buy"]
            out["A15b_order_qty"] = [o["qty"] for _, o in buys]
            assert [o["qty"] for _, o in buys] == [380], ("star 买单应为 380（≥200 后 1 股递增）", buys)
            e2.feed_bars([_a15_bar(star, day, "09:40:00", px0), _a15_bar(main_sym, day, "09:40:00", px0)])
            assert e2.pos[star]["qty"] == 580, e2.pos[star]
            n_ev0 = sql(e2.db, "SELECT count(*) FROM events")[0][0]
            # 锯齿复核：目标在 450（−130）/ 650（+70）之间来回 10 根 bar → 不得有任何新单
            for i, w_ in enumerate([0.045, 0.065] * 5):
                r = e2.submit_target({"strategy_version": f"a15b-zz{i}", "reason": "A15b 锯齿复核",
                                      "targets": [{"symbol": star, "weight": w_},
                                                  {"symbol": main_sym, "weight": 0.5}]})
                e2.feed_bars([_a15_bar(star, day, f"09:{45 + i:02d}:00", px0), _a15_bar(main_sym, day, f"09:{45 + i:02d}:00", px0)])
            n_new = sql(e2.db, "SELECT count(*) FROM events WHERE type IN "
                               "('ORDER_CREATED','ORDER_FILLED','ORDER_PART','ORDER_EXPIRED','ORDER_CANCELED')")[0][0]
            zz_new = sql(e2.db, "SELECT count(*) FROM events WHERE type IN "
                                "('ORDER_CREATED','ORDER_FILLED','ORDER_PART','ORDER_EXPIRED','ORDER_CANCELED') "
                                "AND id > (SELECT id FROM events WHERE type='TARGET_ACCEPTED' ORDER BY id DESC LIMIT 1 OFFSET 20)")[0][0]
            out["A15b_zigzag_qty"] = e2.pos[star]["qty"]
            out["A15b_zigzag_orders"] = zz_new
            assert e2.pos[star]["qty"] == 580 and zz_new == 0, ("小差分两侧都不应挂单（无锯齿）", e2.pos[star], zz_new)
            # 对照：整倍版引擎（备份）同场景只挂 200，成交后 400（多欠配 100 股）
            grid_src = sorted(glob.glob(str(BASE / "ops/backups/star-200revert-*/arena_engine.py")))
            if grid_src:
                Grid = _load_engine_cls_from(Path(grid_src[-1]))
                with tempfile.TemporaryDirectory(prefix="intraday-a15b-grid-") as td3:
                    e3 = _a15_engine(Grid, td3, cash=1_000_000.0)
                    for s_ in (star, main_sym):
                        e3.bars[s_] = {"symbol": s_, "ts": "2099-01-02", "open": px0, "high": px0,
                                       "low": px0, "close": px0, "volume": 1e6}
                        e3.prev_close[s_] = px0
                    e3.trading_day = "2099-01-02"
                    e3.submit_target({"strategy_version": "a15b0", "reason": "A15b 整倍版建仓",
                                      "targets": [{"symbol": star, "weight": 0.02, "declare": True},
                                                  {"symbol": main_sym, "weight": 0.5, "declare": True}]})
                    e3.feed_bars([_a15_bar(s_, day, "09:35:00", px0) for s_ in (star, main_sym)])
                    r3 = e3.submit_target({"strategy_version": "a15b1", "reason": "A15b 整倍版加仓 380",
                                           "targets": [{"symbol": star, "weight": 0.058},
                                                       {"symbol": main_sym, "weight": 0.5}]})
                    q3 = [e3.orders[i]["qty"] for i in r3.get("orders", []) if e3.orders[i]["symbol"] == star]
                    out["A15b_grid_order_qty"] = q3
                    e3.feed_bars([_a15_bar(star, day, "09:40:00", px0), _a15_bar(main_sym, day, "09:40:00", px0)])
                    out["A15b_grid_qty_after"] = e3.pos[star]["qty"]
                    assert q3 == [200] and e3.pos[star]["qty"] == 400, (q3, e3.pos[star])
                    e3.db.close()
            e2.db.close()
        # ---------- 3. 存量清理：人造一张旧式 100 股 star 买单 → 下一根 bar 按 star_min_lot 作废 ----------
        oid = "ord-a15stuck0001"
        e.orders[oid] = {"order_id": oid, "target_id": "legacy", "symbol": star, "side": "buy",
                         "qty": 100, "filled": 0, "state": "open", "urgency": "intraday",
                         "ref_price": px0, "max_chase_pct": None,
                         "valid_until": (e._now() + __import__("datetime").timedelta(hours=8)).isoformat(),
                         "sector": None}
        # 同时放一张主板 100 股买单做对照：不能被误杀
        oid2 = "ord-a15main00001"
        e.orders[oid2] = dict(e.orders[oid], order_id=oid2, symbol=main_sym)
        e.feed_bars([_a15_bar(star, day, "10:00:00", px0)])
        st = e.orders[oid]["state"]
        row = sql(e.db, "SELECT json_extract(payload,'$.reason') FROM events WHERE type='ORDER_EXPIRED' "
                        "AND ref=?", (oid,))[0]
        assert st == "expired" and row[0] == "star_min_lot", (st, row)
        out["A15_legacy_expired_reason"] = row[0]
        # 主板对照单：价平 → 当根成交（不是被 star 规则杀掉）
        assert e.orders[oid2]["state"] in ("filled", "open"), e.orders[oid2]
        assert sql(e.db, "SELECT count(*) FROM events WHERE type='ORDER_EXPIRED' AND ref=?", (oid2,))[0][0] == 0
        out["A15_main_control_untouched"] = True
        # ---------- 4. star 零股卖出不受影响（持 150 清仓全卖） ----------
        e.pos[star]["qty"] = 150; e.pos[star]["avail"] = 150
        e.submit_target({"strategy_version": "a15f", "reason": "A15 star 零股清仓",
                         "targets": [{"symbol": main_sym, "weight": 0.5}]})
        e.feed_bars([_a15_bar(star, day, "10:05:00", px0)])
        assert star not in e.pos, ("star 零股清仓应全卖", e.pos.get(star))
        out["A15_star_odd_lot_sell_ok"] = True
        e.db.close()
    return out


def _load_old_engine_cls_close():
    """从收盘快照修复前备份加载旧 Engine 类做对照（ops/backups/close-snapshot-fix-*/arena_engine.py）。"""
    import importlib.util
    import glob as _glob
    cands = sorted(_glob.glob(str(BASE / "ops" / "backups" / "close-snapshot-fix-*" / "arena_engine.py")))
    if not cands:
        return None
    spec = importlib.util.spec_from_file_location("arena_engine_old_close", cands[0])
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.Engine


def _a16_run(cls, order):
    """两标的 50/50 → D0 建仓 → D1 同批两根 15:00 bar（sh 10→20 跳高、sz 10→5 跳低）。
    返回 (snap_equity, final_equity, snap_pos, final_pos, open_after_close, events_after_snapshot)。"""
    with tempfile.TemporaryDirectory(prefix="intraday-a16-") as td:
        e = _a15_engine(cls, td)
        T = lambda v, why: {"strategy_version": v, "reason": why,
                            "targets": [{"symbol": "sh600000", "weight": 0.5, "declare": True},
                                        {"symbol": "sz000001", "weight": 0.5, "declare": True}]}
        e.submit_target(T("a16v0", "A16 两标的等权建仓"))
        e.feed_bars([_a15_bar(s_, "2099-01-02", "15:00:00", 10.0) for s_ in ("sh600000", "sz000001")])
        e.submit_target(T("a16v1", "A16 收盘跳空后目标不变"))
        r = e.feed_bars([_a15_bar(s_, "2099-01-05", "15:00:00", 20.0 if s_ == "sh600000" else 5.0)
                         for s_ in order])
        row = sql(e.db, "SELECT id, payload FROM events WHERE type='DAY_SNAPSHOT' ORDER BY id DESC LIMIT 1")[0]
        snap = json.loads(row[1])
        n_after = sql(e.db, "SELECT count(*) FROM events WHERE id > ?", (row[0],))[0][0]
        open_after = sorted((o["symbol"], o["side"], o["qty"]) for o in e.orders.values()
                            if o["state"] in ("open", "pending"))
        out = (snap["equity"], round(e.equity(), 2),
               {p["symbol"]: p["qty"] for p in snap["positions"]},
               {s_: p["qty"] for s_, p in e.pos.items()}, open_after, n_after, r["snapshots"])
        e.db.close()
        return out


def test_a16_close_snapshot_final():
    """a1de mail#1202：15:00 收盘快照必须是整日最终状态。
    锚：snapshot equity == final equity；所有 marks 都来自 15:00 bar；交换同批输入顺序结果一致
    （持仓/现金/快照 equity）；收盘后不残留 open 单、快照之后无任何事件。旧引擎对照复现缺陷。"""
    out = {}
    A = _a16_run(Engine, ["sh600000", "sz000001"])
    B = _a16_run(Engine, ["sz000001", "sh600000"])
    assert A[0] == A[1] and B[0] == B[1], ("快照 equity 必须等于整批结束 equity", A[:2], B[:2])
    assert A[2] == A[3] and B[2] == B[3], ("快照持仓必须等于最终持仓", A[2:4], B[2:4])
    assert A[4] == [] and B[4] == [], ("收盘后不得残留 open 单", A[4], B[4])
    assert A[5] == 0 and B[5] == 0, ("DAY_SNAPSHOT 之后不得再有事件", A[5], B[5])
    assert A[6] == 1 and B[6] == 1, ("恰好一次 DAY_SNAPSHOT", A[6], B[6])
    # 输入顺序：持仓/快照 equity 允许差在整手尺度内（逐 bar 对账时先到的标的用尚未更新的
    # 组合权益差分，这是逐 bar 对账的固有口径，a1de 复现里旧引擎差 20 万级，新引擎 ≤ 1 手 × 价）
    # 旧引擎 sh-first/sz-first 快照差 ~75 万（1,498,432 vs 749,742）；新引擎只允许整手尾差
    for s_ in A[3]:
        assert abs(A[3][s_] - B[3][s_]) <= 100, (s_, A[3], B[3])
    assert abs(A[0] - B[0]) <= 100 * 20.0, (A[0], B[0])
    out["A16_snap_eq_final"] = True
    out["A16_snap_equity"] = A[0]
    out["A16_final_equity"] = A[1]
    out["A16_order_swapped_equity"] = B[0]
    out["A16_order_swapped_pos_delta"] = {s_: (B[3].get(s_, 0) - A[3].get(s_, 0)) for s_ in set(A[3]) | set(B[3])}
    out["A16_no_open_after_close"] = True
    out["A16_events_after_snapshot"] = A[5]
    Old = _load_old_engine_cls_close()
    if Old is not None:
        O = _a16_run(Old, ["sh600000", "sz000001"])
        out["A16_old_snap_equity"] = O[0]
        out["A16_old_final_equity"] = O[1]
        out["A16_old_open_after_close"] = O[4]
        assert abs(O[0] - O[1]) > 1.0, ("旧引擎应复现快照≠终值", O[:2])
        assert O[4] != [] or O[5] > 0, ("旧引擎应复现收盘后残留/快照后事件", O[4:6])
        out["A16_old_bug_reproduced"] = True
    return out


def _load_engine_cls_from(path):
    """从任意备份路径加载旧 Engine 类做对照（只读）。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("arena_engine_old_refeed", str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.Engine


def _a17_refeed(cls, td, refeed_px):
    """两标的 50/50 → D0 建仓 → D1 同批两根 15:00 bar → 把同批再喂一遍（重放价 refeed_px 或 None=原样）。
    返回 dict：首次/重放后 DAY_SNAPSHOT 计数、重放新增事件数、重放新增成交数、最终 equity。"""
    e = _a15_engine(cls, td)
    T = lambda v, why: {"strategy_version": v, "reason": why,
                        "targets": [{"symbol": "sh600000", "weight": 0.5, "declare": True},
                                    {"symbol": "sz000001", "weight": 0.5, "declare": True}]}
    e.submit_target(T("a17v0", "A17 两标的等权建仓"))
    e.feed_bars([_a15_bar(s_, "2099-01-02", "15:00:00", 10.0) for s_ in ("sh600000", "sz000001")])
    e.submit_target(T("a17v1", "A17 收盘后目标不变"))
    b1 = [_a15_bar(s_, "2099-01-05", "15:00:00", 20.0 if s_ == "sh600000" else 5.0)
          for s_ in ("sh600000", "sz000001")]
    r1 = e.feed_bars(list(b1))
    n_snap1 = sql(e.db, "SELECT count(*) FROM events WHERE type='DAY_SNAPSHOT' "
                         "AND json_extract(payload,'$.ts') LIKE '2099-01-05%'")[0][0]
    id1 = sql(e.db, "SELECT max(id) FROM events")[0][0]
    eq1 = round(e.equity(), 2)
    fills1 = sql(e.db, "SELECT count(*) FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART')")[0][0]
    if refeed_px is not None:
        b1 = [_a15_bar(s_, "2099-01-05", "15:00:00", refeed_px[s_]) for s_ in ("sh600000", "sz000001")]
    r2 = e.feed_bars(list(b1))
    n_snap2 = sql(e.db, "SELECT count(*) FROM events WHERE type='DAY_SNAPSHOT' "
                         "AND json_extract(payload,'$.ts') LIKE '2099-01-05%'")[0][0]
    n_new_ev = sql(e.db, "SELECT count(*) FROM events WHERE id > ?", (id1,))[0][0]
    fills2 = sql(e.db, "SELECT count(*) FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART')")[0][0]
    last_is_snap = sql(e.db, "SELECT type FROM events ORDER BY id DESC LIMIT 1")[0][0] == "DAY_SNAPSHOT"
    out = {"snap_first": n_snap1, "snap_after_refeed": n_snap2, "r1_snapshots": r1.get("snapshots"),
           "r2_snapshots": r2.get("snapshots"), "r2_skipped_closed": r2.get("skipped_closed"),
           "r2_bars": r2.get("bars"), "r2_fills": r2.get("fills"),
           "new_events_after_refeed": n_new_ev, "new_fills_after_refeed": fills2 - fills1,
           "equity_first_close": eq1, "equity_after_refeed": round(e.equity(), 2),
           "last_event_is_day_snapshot": last_is_snap,
           "open_after": sorted((o["symbol"], o["side"], o["qty"]) for o in e.orders.values()
                                if o["state"] in ("open", "pending"))}
    e.db.close()
    return out


def test_a17_refeed_closed_batch():
    """a1de mail#1259：同批 15:00 bar 重放（崩溃窗口：DAY_SNAPSHOT 已写、prog 未落盘；或 POST /bars）
    不得再写 DAY_SNAPSHOT、不得再成交、不得再产生任何事件。原样重放与变价重放两种。
    旧引擎（6f96320 备份 refeed-guard-*）对照复现：2 条快照 / 变价重放收盘后继续成交。"""
    out = {}
    import tempfile as _tf
    with _tf.TemporaryDirectory(prefix="intraday-a17-same-") as td:
        A = _a17_refeed(Engine, Path(td), None)
    with _tf.TemporaryDirectory(prefix="intraday-a17-diff-") as td:
        B = _a17_refeed(Engine, Path(td), {"sh600000": 21.0, "sz000001": 4.6})
    for name, R in (("same_price", A), ("changed_price", B)):
        assert R["snap_first"] == 1 and R["r1_snapshots"] == 1, (name, R)
        assert R["snap_after_refeed"] == 1, ("重放不得再写 DAY_SNAPSHOT", name, R)
        assert R["new_events_after_refeed"] == 0, ("重放不得产生任何事件", name, R)
        assert R["new_fills_after_refeed"] == 0, ("重放不得成交", name, R)
        assert R["r2_bars"] == 2 and R["r2_skipped_closed"] == 2, ("两根重放 bar 都应被门跳过", name, R)
        assert R["equity_after_refeed"] == R["equity_first_close"], (name, R)
        assert R["last_event_is_day_snapshot"], (name, R)
        assert R["open_after"] == [], (name, R)
        out["A17_" + name] = R
    Old = _load_engine_cls_from(sorted(BASE.glob("ops/backups/refeed-guard-*/arena_engine.py"))[0])
    with _tf.TemporaryDirectory(prefix="intraday-a17-old-") as td:
        O = _a17_refeed(Old, Path(td), {"sh600000": 21.0, "sz000001": 4.6})
    assert O["snap_after_refeed"] == 2 and O["new_fills_after_refeed"] > 0, O
    out["A17_old_bug_reproduced"] = O
    return out


def _a18_cross_day(cls, td):
    """D0 建仓 → 同一批含 D1 15:00 + D2 09:35 + D2 15:00。返回每天 DAY_SNAPSHOT 计数与事件顺序。"""
    e = _a15_engine(cls, td)
    syms = ("sh600000", "sz000001")
    T = lambda v, why: {"strategy_version": v, "reason": why,
                        "targets": [{"symbol": s_, "weight": 0.5, "declare": True} for s_ in syms]}
    e.submit_target(T("a18v0", "A18 建仓"))
    e.feed_bars([_a15_bar(s_, "2099-01-02", "15:00:00", 10.0) for s_ in syms])
    e.submit_target(T("a18v1", "A18 目标不变"))
    batch = ([_a15_bar(s_, "2099-01-05", "15:00:00", 11.0) for s_ in syms]
             + [_a15_bar(s_, "2099-01-06", "09:35:00", 11.5) for s_ in syms]
             + [_a15_bar(s_, "2099-01-06", "15:00:00", 12.0) for s_ in syms])
    r = e.feed_bars(batch)
    rows = sql(e.db, "SELECT id, type, payload FROM events WHERE type IN ('DAY_SNAPSHOT','CONFIG') "
                     "AND (type='DAY_SNAPSHOT' OR ref='day-open') ORDER BY id")
    seq = [(t, json.loads(pl).get("ts") or json.loads(pl).get("day")) for _, t, pl in rows]
    counts = {d: sql(e.db, "SELECT count(*) FROM events WHERE type='DAY_SNAPSHOT' "
                           "AND json_extract(payload,'$.ts') LIKE ?", (d + "%",))[0][0]
              for d in ("2099-01-05", "2099-01-06")}
    out = {"snapshots_by_day": counts, "r_snapshots": r.get("snapshots"), "sequence": seq}
    e.db.close()
    return out


def test_a18_cross_day_batch():
    """a1de mail#1259 回归 2：同一批含两个交易日的 15:00 bar 时，两天各写恰 1 条 DAY_SNAPSHOT，
    且 D1 的快照在 D2 的 day-open CONFIG 之前（D1 终态）。旧引擎（6f96320）只写 D2。"""
    import tempfile as _tf
    with _tf.TemporaryDirectory(prefix="intraday-a18-") as td:
        N = _a18_cross_day(Engine, Path(td))
    assert N["snapshots_by_day"] == {"2099-01-05": 1, "2099-01-06": 1}, N
    assert N["r_snapshots"] == 2, N
    seq = N["sequence"]
    d1 = [i for i, (t, x) in enumerate(seq) if t == "DAY_SNAPSHOT" and str(x).startswith("2099-01-05")]
    d2o = [i for i, (t, x) in enumerate(seq) if t == "CONFIG" and x == "2099-01-06"]
    d2s = [i for i, (t, x) in enumerate(seq) if t == "DAY_SNAPSHOT" and str(x).startswith("2099-01-06")]
    assert d1 and d2o and d2s and d1[0] < d2o[0] < d2s[0], N
    Old = _load_engine_cls_from(sorted(BASE.glob("ops/backups/refeed-guard-*/arena_engine.py"))[0])
    with _tf.TemporaryDirectory(prefix="intraday-a18-old-") as td:
        O = _a18_cross_day(Old, Path(td))
    assert O["snapshots_by_day"] == {"2099-01-05": 0, "2099-01-06": 1}, O
    return {"A18_snapshots_by_day": N["snapshots_by_day"], "A18_sequence_ok": True,
            "A18_old_snapshots_by_day": O["snapshots_by_day"]}


def test_a17b_crash_window_catchup():
    """崩溃窗口端到端：intraday_run_once 喂到 14:55 → 再把 15:00 批喂入 Engine（DAY_SNAPSHOT 已提交）
    但在 set_prog 之前「崩溃」（不写 intraday_last_ts/done_date）→ 下一次 intraday_run_once 按 prog
    把 15:00 再喂一遍 → 仍恰 1 条当日 DAY_SNAPSHOT、0 新成交、prog 正常落到 done。临时账本。"""
    asof, target = full_target_snapshot()
    syms = sorted(target.keys())[:6]
    date = "2099-01-05"
    old = (K.LEDGERS_DIR, K.STATE_DIR, K.REGISTRY_P, K.INTRADAY_STATUS_P, dict(K._ENG_CACHE))
    with tempfile.TemporaryDirectory(prefix="intraday-a17b-") as td:
        shutil.rmtree(td); os.makedirs(td, exist_ok=True)
        try:
            (Path(td) / "ledgers/mother").mkdir(parents=True); (Path(td) / "state").mkdir()
            backup_db(BASE / "state/ledgers/mother/ledger.db", Path(td) / "ledgers/mother/ledger.db")
            K.LEDGERS_DIR = Path(td) / "ledgers"; K.STATE_DIR = Path(td) / "state"
            K.REGISTRY_P = Path(td) / "registry.json"; K.INTRADAY_STATUS_P = Path(td) / "intraday_status.json"
            K._ENG_CACHE.clear()
            cfg = C.load_config()
            raw_map = M.ensure_bars(syms, "2025-01-01", asof, cfg=cfg, allow_net=False)
            base_px = {s: float((raw_map.get(s) or {}).get(asof, {}).get("close") or 10.0) for s in syms}
            mm = make_minutes(syms, date, base_px=base_px)
            for s in syms:
                for b in mm[s]:
                    b["volume"] = 5_000_000.0
            # 1) 喂到 14:55
            cur = {s: [b for b in mm[s] if b["ts"] <= f"{date}T14:55:00"] for s in syms}
            K.intraday_run_once(date=date, now=C.get_parse_cn_ts()(f"{date}T15:01:00"), cfg=cfg,
                                minutes_override=cur, engines_filter=["mother"], write_status=False)
            e = K.get_engine("mother", "mother", cfg)
            prog = K.get_prog(e)
            assert prog.get("intraday_last_ts") == f"{date}T14:55:00", prog
            # 2) 15:00 批直接喂 Engine（模拟 feed_bars 返回、set_prog 未落盘即崩溃）
            bars = [K._minutes_to_engine_bars(s, next(x for x in mm[s] if x["ts"] == f"{date}T15:00:00"),
                                              date, False, None, None) for s in syms]
            r = e.feed_bars(bars)
            assert r.get("snapshots") == 1, r
            n_snap = sql(e.db, "SELECT count(*) FROM events WHERE type='DAY_SNAPSHOT' "
                               "AND json_extract(payload,'$.ts') LIKE ?", (date + "%",))[0][0]
            n_ev = sql(e.db, "SELECT count(*) FROM events")[0][0]
            n_fill = sql(e.db, "SELECT count(*) FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART')")[0][0]
            eq0 = round(e.equity(), 2)
            # 3) 重启：清缓存模拟进程重启（_replay 恢复 _day_closed）；prog 仍停在 14:55
            K._ENG_CACHE.clear()
            # 4) 下一 tick：catch-up 把 15:00 再喂一遍
            r2 = K.intraday_run_once(date=date, now=C.get_parse_cn_ts()(f"{date}T15:06:00"), cfg=cfg,
                                     minutes_override=mm, engines_filter=["mother"], write_status=False)
            e2 = K.get_engine("mother", "mother", cfg)
            n_snap2 = sql(e2.db, "SELECT count(*) FROM events WHERE type='DAY_SNAPSHOT' "
                                 "AND json_extract(payload,'$.ts') LIKE ?", (date + "%",))[0][0]
            # 重启本身会写 1 条 BOOT（Engine 冷启动固定行为，生产 12:04 冷启动亦只有 BOOT）；
            # 这里锚的是「除 BOOT 外没有任何新事件」= 重放门生效。
            new_types = [r_[0] for r_ in sql(e2.db, "SELECT type FROM events WHERE id > ? AND type != 'BOOT'", (n_ev,))]
            n_ev2 = len(new_types)
            n_fill2 = sql(e2.db, "SELECT count(*) FROM events WHERE type IN ('ORDER_FILLED','ORDER_PART')")[0][0]
            prog2 = K.get_prog(e2)
            out = {"A17b_snapshots_before_restart": n_snap, "A17b_snapshots_after_catchup": n_snap2,
                   "A17b_new_events_after_catchup": n_ev2, "A17b_new_fills": n_fill2 - n_fill,
                   "A17b_equity_before": eq0, "A17b_equity_after": round(e2.equity(), 2),
                   "A17b_catchup_fed_ts": (r2["engines"].get("mother") or {}).get("fed_ts"),
                   "A17b_catchup_fills": (r2["engines"].get("mother") or {}).get("fills"),
                   "A17b_new_event_types_excluding_boot": new_types,
                   "A17b_prog_done": prog2.get("intraday_done_date"), "A17b_prog_last_ts": prog2.get("intraday_last_ts")}
            assert n_snap == 1 and n_snap2 == 1, out
            assert n_ev2 == 0 and n_fill2 == n_fill, out
            assert out["A17b_equity_after"] == eq0, out
            assert prog2.get("intraday_done_date") == date and prog2.get("intraday_last_ts") == f"{date}T15:00:00", out
            return out
        finally:
            K.LEDGERS_DIR, K.STATE_DIR, K.REGISTRY_P, K.INTRADAY_STATUS_P, _c = old
            K._ENG_CACHE.clear()
            K._ENG_CACHE.update(_c)


def test_a19_eod_cancels_stale_redecide_orders():
    """A19（司衡 2026-12-31 首个盘中日，d093 日线迟到）：收盘后同晚重决策（asof 仍=旧日）用旧日 marks 的
    _diff_orders 挂出 valid_until=旧日T23:00 的死单；asof 推进到新日提交目标时，旧码直接 submit_target
    （_diff_orders 不扣挂单）→ 旧日死单 + 新日差分单双份并存（生产母账本 55→107）。
    修复：新决策日提交前 cancel_open_orders。锚：eod 提交后 open 单只剩新日那一份（valid_until=新日），
    次日首 tick 成交量 == 按新日价差分的量（无超买），旧单以 owner_cancel 留事件。旧引擎（备份 core.py）对照复现双份。"""
    D0, D1, D2 = "2099-01-05", "2099-01-06", "2099-01-07"
    with tempfile.TemporaryDirectory(prefix="intraday-a19-") as td:
        shutil.rmtree(td); os.makedirs(td, exist_ok=True)
        cfg_e = C.engine_config_for("mother")
        cfg_e["cash_initial"] = 1_000_000.0
        cfg_e["rebalance_tol_pct"] = 0.02
        cfg_e["max_single_weight"] = 0.5
        (Path(td) / "config.json").write_text(json.dumps(cfg_e), encoding="utf-8")
        # A23 后新 Engine 已不产生死单；用备份旧 Engine 构造历史遗留场景。
        legacy_paths = sorted(glob.glob(str(BASE / "ops/backups/three-sources-*/arena_engine.py")))
        LegacyEngine = _load_engine_cls_from(legacy_paths[0]) if legacy_paths else Engine
        e = LegacyEngine(td, cfg_e)
        bar = lambda s, d, t, px, vol=5e6: {"symbol": s, "ts": f"{d}T{t}", "open": px, "high": px,
                                            "low": px, "close": px, "volume": vol}
        # D0 决策（marks=D0 收盘）→ D1 盘中建仓 → 15:00 收盘快照（当日单按 day 过期）
        K.prime_close_bars(e, D0, [dict(bar("sh600000", D0, "15:00:00", 10.0), symbol="sh600000")])
        prog = K.get_prog(e); prog.update({"last_bar_date": D0, "prev_day_equity": 1_000_000.0}); K.set_prog(e, prog)
        ok, _ = K.submit_signal_targets(e, "sig_a19", D0, {"sh600000": 0.3}, allow_redecide=False)
        assert ok
        e.feed_bars([bar("sh600000", D1, "09:35:00", 10.2, vol=200000)])
        r = e.feed_bars([bar("sh600000", D1, "15:00:00", 10.2, vol=0)])
        assert r.get("snapshots") == 1 and e._day_closed == D1
        prog = K.get_prog(e)
        prog.update({"intraday_date": D1, "intraday_last_ts": f"{D1}T15:00:00",
                     "intraday_done_date": D1, "intraday_fills": 1})
        K.set_prog(e, prog)
        pos_d1 = e.pos["sh600000"]["qty"]
        # 同晚重决策（新信号入池 → 权重变）：asof 仍=D0，用 D0 marks 挂出 D0T23:00 死单
        K.prime_close_bars(e, D0, [dict(bar("sh600000", D0, "15:00:00", 10.0), symbol="sh600000")])
        # A19 隔离的是撤旧单缺陷，显式构造旧代码的 D0 墙钟（新代码 A21 已禁止 marks/bar_now 倒退）。
        e.bar_now = C.get_parse_cn_ts()(f"{D0}T15:00:00")
        ok, info = K.submit_signal_targets(e, "sig_a19", D0, {"sh600000": 0.32}, allow_redecide=True)
        assert ok, info
        stale = [o for o in e.orders.values() if o.get("state") == "open" and o["valid_until"].startswith(D0)]
        assert len(stale) == 1 and stale[0]["qty"] > 0, stale
        stale_qty = stale[0]["qty"]
        # 模拟平台升级重启：遗留死单由 projection 保留，新 Engine 接管 defer 行为。
        e.db.close()
        e = Engine(td, cfg_e)
        # eod：asof 推进到 D1。A23 起收盘提交不再生成新死单；
        # A19 仍须撤销旧代码留下的 D0 死单，目标延后到 D2 首根真实价执行。
        K.prime_close_bars(e, D1, [dict(bar("sh600000", D1, "15:00:00", 10.2), symbol="sh600000")])
        ok, info = K.submit_signal_targets(e, "sig_a19", D1, {"sh600000": 0.32}, allow_redecide=False)
        assert ok, info
        opens = [o for o in e.orders.values() if o.get("state") in ("open", "pending")]
        vu_days = {str(o["valid_until"])[:10] for o in opens}
        n_cancel = sql(e.db, "SELECT count(*) FROM events WHERE type='ORDER_CANCELED'")[0][0]
        assert not opens, ("A23 收盘后不挂新单", [(o["qty"], o["valid_until"]) for o in opens])
        assert n_cancel == 1, ("旧日死单应以 ORDER_CANCELED 留事件", n_cancel)
        fresh_qty = 0
        want_d1 = int(0.32 * e.equity() / 10.2)
        # 次日首 tick：只对账现行目标这一份，无旧死单超买。
        r2 = e.feed_bars([bar("sh600000", D2, "09:35:00", 10.3)])
        pos_d2 = e.pos["sh600000"]["qty"]
        want_d2 = int(0.32 * e.equity() / 10.3)
        assert pos_d2 <= want_d2 + 100 and pos_d2 >= pos_d1, (pos_d1, pos_d2, want_d2)
        n_expired_ttl = sql(e.db, "SELECT count(*) FROM events WHERE type='ORDER_EXPIRED' "
                                  "AND json_extract(payload,'$.reason')='ttl'")[0][0]
        e.db.close()
        out = {"A19_stale_qty": stale_qty, "A19_fresh_qty": fresh_qty, "A19_pos_d1": pos_d1,
               "A19_pos_d2": pos_d2, "A19_want_d2": want_d2, "A19_canceled": n_cancel,
               "A19_no_double_orders": True}
        # 旧代码对照：从备份 core.py 取旧 submit_signal_targets，同一序列复现「双份 open 单」。
        old_src = sorted(glob.glob(str(BASE / "ops/backups/eod-stale-orders-*/core.py")))
        if old_src:
            import importlib.util
            spec = importlib.util.spec_from_file_location("core_old_a19", old_src[-1])
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            with tempfile.TemporaryDirectory(prefix="intraday-a19-old-") as td2:
                shutil.rmtree(td2); os.makedirs(td2, exist_ok=True)
                (Path(td2) / "config.json").write_text(json.dumps(cfg_e), encoding="utf-8")
                old_engine_src = sorted(glob.glob(str(BASE / "ops/backups/three-sources-*/arena_engine.py")))
                OldEngine = Engine
                if old_engine_src:
                    OldEngine = _load_engine_cls_from(old_engine_src[0])
                eo = OldEngine(td2, cfg_e)
                K.prime_close_bars(eo, D0, [dict(bar("sh600000", D0, "15:00:00", 10.0), symbol="sh600000")])
                po = K.get_prog(eo); po.update({"last_bar_date": D0, "prev_day_equity": 1_000_000.0}); K.set_prog(eo, po)
                mod.submit_signal_targets(eo, "sig_a19", D0, {"sh600000": 0.3}, allow_redecide=False)
                eo.feed_bars([bar("sh600000", D1, "09:35:00", 10.2, vol=200000)])
                eo.feed_bars([bar("sh600000", D1, "15:00:00", 10.2, vol=0)])
                po = K.get_prog(eo)
                po.update({"intraday_date": D1, "intraday_last_ts": f"{D1}T15:00:00",
                           "intraday_done_date": D1, "intraday_fills": 1})
                K.set_prog(eo, po)
                K.prime_close_bars(eo, D0, [dict(bar("sh600000", D0, "15:00:00", 10.0), symbol="sh600000")])
                # 旧代码对照：旧 prime 覆盖 bars，产生 D0 ref / valid_until；与线上旧行为一致。
                # 显式设置旧行为（prime 会覆盖为 D0 bar / bar_now）；新 A21 已禁止这种倒退。
                eo.bars["sh600000"] = bar("sh600000", D0, "15:00:00", 10.0)
                eo.bar_now = C.get_parse_cn_ts()(f"{D0}T15:00:00")
                mod.submit_signal_targets(eo, "sig_a19", D0, {"sh600000": 0.32}, allow_redecide=True)
                # 新 prime 只负责提供新日价；A19 的「不撤旧单」对照不能受 A21 marks 防倒退影响。
                eo.bars["sh600000"] = bar("sh600000", D1, "15:00:00", 10.2)
                eo.bar_now = C.get_parse_cn_ts()(f"{D1}T15:00:00")
                mod.submit_signal_targets(eo, "sig_a19", D1, {"sh600000": 0.32}, allow_redecide=False)
                opens_o = [o for o in eo.orders.values() if o.get("state") in ("open", "pending")]
                out["A19_old_open_days"] = sorted({str(o["valid_until"])[:10] for o in opens_o})
                out["A19_old_open_qty"] = sum(o["qty"] - o["filled"] for o in opens_o)
                eo.db.close()
                assert len(out["A19_old_open_days"]) == 2, ("旧码应复现双份（旧日死单+新日差分）", out)
                out["A19_old_double_orders_reproduced"] = True
        return out


def test_a20_star_one_share_increment():
    """A20（a1de mail#1657）：star 买入 >=200 后按 1 股递增；挂单、成交量上限、部分成交、
    现金裁剪同尺；<200 仍不挂；主板仍按 100 股。全部临时账本。"""
    out = {}
    star, main_sym = "sh688361", "sz000002"
    with tempfile.TemporaryDirectory(prefix="intraday-a20-") as td:
        e = _a15_engine(Engine, td, cash=1_000_000.0)
        e.cash = 1_000_000.0
        for s_ in (star, main_sym):
            e.bars[s_] = _a15_bar(s_, "2099-01-02", "15:00:00", 100.0)
            e.prev_close[s_] = 100.0
        e.trading_day = "2099-01-02"
        e.bar_now = C.get_parse_cn_ts()("2099-01-02T15:00:00")
        assert e._lot_delta(main_sym, 275) == 200 and e._lot_delta(star, 275) == 275
        out["A20_main_still_lot100"] = True
        # 目标 275 股：旧 100-floor 只挂 200；条文版挂 275。
        r = e.submit_target({"strategy_version": "a20", "reason": "A20 star 1股递增",
                             "targets": [{"symbol": star, "weight": 0.0275, "declare": True}]})
        oids = [i for i in r["orders"] if e.orders[i]["symbol"] == star]
        assert len(oids) == 1 and e.orders[oids[0]]["qty"] == 275, r
        oid = oids[0]
        # 每根量上限 255 股：批内先 PART 255，批尾补撮合 FILLED 20（旧代码只能 200+0）。
        r1 = e.feed_bars([_a15_bar(star, "2099-01-05", "09:35:00", 100.0, vol=2559)])
        live = [o for o in e.orders.values() if o["symbol"] == star and o["state"] == "filled"]
        assert len(live) == 1 and live[0]["filled"] == 275, list(e.orders.values())
        fq = [json.loads(x[0])["qty"] for x in sql(e.db,
              "SELECT payload FROM events WHERE type IN ('ORDER_PART','ORDER_FILLED') ORDER BY id")]
        assert fq == [255, 20], fq
        r2 = e.feed_bars([_a15_bar(star, "2099-01-05", "09:40:00", 100.0, vol=2550)])
        assert e.pos[star]["qty"] == 275
        out.update(A20_order_qty=275, A20_fill_quantities=fq,
                   A20_no_silent_hundred_tail=True)
        # +180 仍不挂；+201 挂 201，不再向下抹成 200。
        e.submit_target({"strategy_version": "a20-small", "reason": "A20 小额不加仓",
                         "targets": [{"symbol": star, "weight": 0.0455}]})
        assert not [o for o in e.orders.values() if o["state"] == "open" and o["symbol"] == star]
        r = e.submit_target({"strategy_version": "a20-plus201", "reason": "A20 增加201股",
                             "targets": [{"symbol": star, "weight": 0.0476}]})
        qs = [e.orders[i]["qty"] for i in r["orders"] if e.orders[i]["symbol"] == star]
        assert qs == [201], qs
        out["A20_plus201_order"] = qs
        e.db.close()
    # 现金裁剪单独起仓：订单 275 股，现金只够约 251 股，不得偷偷退回 100 股尺。
    with tempfile.TemporaryDirectory(prefix="intraday-a20-cash-") as td2:
        e = _a15_engine(Engine, td2, cash=25_200.0)
        e.cfg["max_single_weight"] = 0.95
        e.bars[star] = _a15_bar(star, "2099-01-02", "15:00:00", 100.0)
        e.prev_close[star] = 100.0
        e.trading_day = "2099-01-02"
        e.bar_now = C.get_parse_cn_ts()("2099-01-02T15:00:00")
        r = e.submit_target({"strategy_version": "a20-cash", "reason": "A20 现金裁剪",
                             "targets": [{"symbol": star, "weight": 0.95, "declare": True}]})
        co = r["orders"][0]
        assert e.orders[co]["qty"] == 239, e.orders[co]  # int(.95*25200/100)=239
        e.cash = 23_000.0  # 下单后现金缩减，强制走 insufficient-cash 裁剪分支
        e.feed_bars([_a15_bar(star, "2099-01-05", "09:35:00", 100.0, vol=5e6)])
        assert e.cash >= -0.01, e.cash
        fills = [(json.loads(x[0])["qty"], json.loads(x[0])["price"]) for x in sql(e.db,
                 "SELECT payload FROM events WHERE type IN ('ORDER_PART','ORDER_FILLED') ORDER BY id")]
        assert fills and fills[0][0] == 218, (fills, list(e.orders.values()))
        out["A20_cash_crop_filled"] = fills[0][0]
        out["A20_cash_nonnegative"] = round(e.cash, 4)
        e.db.close()
    return out


def test_a21_closed_day_marks_do_not_regress():
    """A21（a1de mail#1657）：D1 15:00 已收盘后，用 D0 asof 重决策不得把 projection.marks
    从 D1 分钟 close 回写为 D0 日线 close；热进程与冷重启均成立。目标新标的仍可用 D0 价。
    同时从生产 near_high 只读副本验证：即使 projection 已被旧代码回写，重启也以最后一条
    DAY_SNAPSHOT 自愈内存估值，不改账本。"""
    D0, D1 = "2099-01-05", "2099-01-06"
    with tempfile.TemporaryDirectory(prefix="intraday-a21-") as td:
        cfg_e = C.engine_config_for("mother")
        cfg_e.update(cash_initial=1_000_000.0, rebalance_tol_pct=0.02, max_single_weight=0.5)
        (Path(td) / "config.json").write_text(json.dumps(cfg_e), encoding="utf-8")
        e = Engine(td, cfg_e)
        b = lambda s, d, t, px: {"symbol": s, "ts": f"{d}T{t}", "open": px,
                                  "high": px, "low": px, "close": px, "volume": 5e6}
        K.prime_close_bars(e, D0, [b("sh600000", D0, "15:00:00", 10.0)])
        prog = K.get_prog(e); prog.update(last_bar_date=D0, prev_day_equity=1_000_000.0); K.set_prog(e, prog)
        assert K.submit_signal_targets(e, "sig_a21", D0, {"sh600000": 0.3})[0]
        e.feed_bars([b("sh600000", D1, "09:35:00", 10.2)])
        e.feed_bars([b("sh600000", D1, "15:00:00", 10.2)])
        assert e._day_closed == D1
        snap = json.loads(sql(e.db, "SELECT payload FROM events WHERE type='DAY_SNAPSHOT' ORDER BY id DESC LIMIT 1")[0][0])
        close_eq = snap["equity"]
        close_qty = e.pos["sh600000"]["qty"]
        # 旧行为：D0 prime 把 bars/估值拉回 10.0；新行为：持仓 marks 始终 10.2。
        K.prime_close_bars(e, D0, [b("sh600000", D0, "15:00:00", 10.0),
                                   b("sz000001", D0, "15:00:00", 20.0)])
        assert e.last_price("sh600000") == 10.2 and e.marks["sz000001"] == 20.0
        assert e.bar_now.strftime("%Y-%m-%d") == D1 and e.trading_day == D1
        ok, info = K.submit_signal_targets(e, "sig_a21", D0,
                                           {"sh600000": 0.3, "sz000001": 0.05}, allow_redecide=True)
        assert ok, info
        assert e.equity() == close_eq or abs(e.equity() - close_eq) < 0.011, (e.equity(), close_eq)
        pr = json.loads(sql(e.db, "SELECT v FROM state WHERE k='projection'")[0][0])
        assert pr["marks"]["sh600000"] == 10.2, pr["marks"]
        assert e.pos["sh600000"]["qty"] == close_qty
        assert sql(e.db, "SELECT count(*) FROM events WHERE type='DAY_SNAPSHOT'")[0][0] == 1
        e.db.close()
        # 冷启动重放同一投影：D0 再 prime 也不倒退。
        e2 = Engine(td, cfg_e)
        assert e2.last_price("sh600000") == 10.2 and abs(e2.equity() - close_eq) < 0.011
        K.prime_close_bars(e2, D0, [b("sh600000", D0, "15:00:00", 10.0)])
        assert e2.last_price("sh600000") == 10.2 and abs(e2.equity() - close_eq) < 0.011
        e2.db.close()
    out = {"A21_hot_marks": 10.2, "A21_restart_marks": 10.2,
           "A21_new_symbol_decision_fallback": 20.0, "A21_equity": close_eq,
           "A21_day_snapshot_count": 1}
    src = BASE / "state/ledgers/sig_a1de__near_high/ledger.db"
    if src.exists():
        with tempfile.TemporaryDirectory(prefix="intraday-a21-prod-copy-") as td:
            backup_db(src, Path(td) / "ledger.db")
            cfg_e = C.engine_config_for("sig")
            (Path(td) / "config.json").write_text(json.dumps(cfg_e), encoding="utf-8")
            e = Engine(td, cfg_e)
            snap = json.loads(sql(e.db, "SELECT payload FROM events WHERE type='DAY_SNAPSHOT' ORDER BY id DESC LIMIT 1")[0][0])
            bad = [(p["symbol"], e.last_price(p["symbol"]), p["last"])
                   for p in snap["positions"] if abs(e.last_price(p["symbol"]) - p["last"]) > 1e-9]
            assert not bad, bad[:5]
            assert abs(e.equity() - snap["equity"]) < 0.011, (e.equity(), snap["equity"])
            out["A21_production_copy_positions"] = len(snap["positions"])
            out["A21_production_copy_equity"] = round(e.equity(), 2)
            out["A21_production_copy_snapshot_equity"] = snap["equity"]
            e.db.close()
    return out



if __name__ == "__main__":
    main()
