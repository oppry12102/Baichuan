#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""开盘前影子预演（zero 生产写入）：把每个账本 ledger.db 用 sqlite backup 拷到临时目录，
按当前 engine 代码重放，再喂「下一交易日 09:35 / 15:00 平盘 bar」（价=上一日 marks），
输出该日会发生的订单/成交/现金/残留单/余额不足过期 —— 让开盘前能先看见结果。

用法（宿主机）：
  python3 /home/oppry/work/xusi/share/stock-live/tools/open_preflight.py            # 全账本
  python3 .../open_preflight.py --only e62e__directional_impact --scale 1.03       # 单账本 + 跳空
  python3 .../open_preflight.py --json                                              # 机器读

口径与边界（写清楚免得误读）：
- 不写任何生产文件（临时目录跑完删）；生产 ledger 只以 mode=ro 读一次做 backup。
- bar 价：账本 projection.marks（上一交易日收盘）→ 缺的用 position.last_price → 再缺用
  挂单 ref_price → 再缺用 **cache/bars 的未复权收盘**（`M.load_local_bars(sym)`，只取需要的
  标的，不整份读 ctx）→ 仍缺才退回 `state/ctx/ctx_<asof>.json` 的日线 close，并在输出里
  用 `ctx_fallback_syms` 标出来。--scale 可整体缩放做跳空压力。
  **为什么不能直接用 ctx 兜底**（4741 mail#4838）：ctx 的 bars 是 `build_ctx` 里
  `ca.adjusted_view` 的**后复权**价（分红再投资口径），而账本 marks / 成交 / 引擎撮合都是
  **未复权**。用后复权价当兜底会让 `want_qty=int(round(w*eq/px))` 按偏高的价算 →
  预演少买、少用现金（实测中位 +3.90%、最大 +49.12%，全部偏高方向），真实开盘需要的现金
  被低估。ctx 兜底因此只作最后一路且显式标注。
- volume 用 6e6（成交量上限 10% = 600k 股，足够覆盖整手单）；涨跌停/公司行动/停牌都不模拟
  （真实开盘若遇涨跌停/停牌，会与预演不一致——这是预演，不是保证）。
- 只报告「晴雨表」：每账本 cash 最小值 / 是否负现金 / fills / insufficient_cash 过期数 /
  残留 open 单 / 是否写入 DAY_SNAPSHOT。
"""
import argparse
import glob
import json
import os
import shutil
import sqlite3
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(BASE, "src"))
import common as C  # noqa: E402


def _next_trade_day(asof):
    """预演日期：max(asof+1 天, 今天北京) 起第一个工作日（跳过周六日）。

    为什么用「今天」兜底：开盘前预演时 asof 还是上一交易日、而「下一个交易日」是
    未来的工作日；若 asof 之后紧接着是节假日（如 12-31 之后 01-01 休市），单纯
    asof+1 会落到休市日（引擎此刻跑出来 day_open 会跳到假日，不真实）。
    仍不含节假日日历（无权威源）；要指定日期用 --day。
    """
    from datetime import date, timedelta
    asof_d = date.fromisoformat(asof)
    try:
        today = date.fromisoformat(str(C.today_bj())[:10])
    except Exception:  # noqa: BLE001
        today = asof_d
    d = max(asof_d + timedelta(days=1), today)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.isoformat()


def _raw_close_map(asof, syms):
    """cache/bars 未复权收盘（引擎撮合口径），只取需要的 syms。返回 {sym: close}。"""
    import market as M
    out = {}
    for k in sorted(syms):
        try:
            bars = M.load_local_bars(k) or {}
            ks = sorted(d for d in bars if d <= asof)
            if not ks:
                continue
            v = bars[ks[-1]].get("close")
            if v:
                out[k] = round(float(v), 2)
        except Exception:  # noqa: BLE001
            continue
    return out


def _load_registry():
    """state/registry.json（盘中喂价名单 core._intraday_engine_targets 的同源数据）。缺失 → None。"""
    p = os.path.join(BASE, "state", "registry.json")
    if not os.path.exists(p):
        return None
    try:
        d = json.load(open(p))
    except Exception:  # noqa: BLE001
        return None
    return d if isinstance(d, dict) else None


def _last_close_from_ctx(asof):
    p = os.path.join(BASE, "state", "ctx", f"ctx_{asof}.json")
    if not os.path.exists(p):
        return {}
    try:
        d = json.load(open(p))
    except Exception:
        return {}
    return {s: round(b[-1]["close"], 2) for s, b in (d.get("bars") or {}).items()
            if b and b[-1].get("close")}


def sim_one(name, asof=None, scale=1.0, day=None):
    d = os.path.join(BASE, "state", "ledgers", name)
    f = os.path.join(d, "ledger.db")
    if not os.path.exists(f):
        return {"ledger": name, "error": "no ledger.db"}
    td = tempfile.mkdtemp(prefix="preflight-")
    try:
        s = sqlite3.connect(f"file:{f}?mode=ro", uri=True)
        dd = sqlite3.connect(os.path.join(td, "ledger.db"))
        s.backup(dd)
        dd.close()
        s.close()
        if os.path.exists(os.path.join(d, "config.json")):
            shutil.copy(os.path.join(d, "config.json"), os.path.join(td, "config.json"))
        Engine = C.get_engine_cls()
        cfg = None
        if os.path.exists(os.path.join(td, "config.json")):
            cfg = json.load(open(os.path.join(td, "config.json")))
        e = Engine(td, cfg)
        if not e.current_target:
            return {"ledger": name, "error": "no current_target"}
        asof_source = "arg" if asof else "trading_day"
        if not asof:
            asof = e.trading_day
        if not asof:
            # 账本没有 CONFIG day-open 事件（如测试用合成账本）：取最后一条事件日兜底
            r0 = e.db.execute("select max(ts) from events").fetchone()
            asof = str((r0[0] if r0 else "") or "")[:10] or None
            asof_source = "last_event"
        # 实盘会不会喂这个账本（4741 mail#4914 提醒1）：盘中名单 = mother + registry 里
        # present=true 且有 target_portfolio 的信号。退市账本（present=false）实盘不再喂价，
        # 它的预演行只是历史对账；活跃但无 target_portfolio（空仓日）同样不喂。
        reg = _load_registry()
        sid = name[4:] if name.startswith("sig_") else None
        if sid is None:
            present, fed = True, True
        elif reg is None or sid not in reg:
            present, fed = None, None
        else:
            ent = reg.get(sid) or {}
            present = bool(ent.get("present", True))
            fed = present and bool(ent.get("target_portfolio"))
        day = day or _next_trade_day(asof)
        proj = {}
        row = e.db.execute("select v from state where k='projection'").fetchone()
        if row:
            proj = json.loads(row[0])
        marks = dict(proj.get("marks") or {})
        syms = set(marks) | set(proj.get("positions") or {})
        for t in e.current_target.get("targets", []):
            syms.add(t["symbol"])
        for o in e.orders.values():
            if o["state"] in ("open", "pending"):
                syms.add(o["symbol"])

        raw_close = _raw_close_map(asof, syms)
        ctx_last = {}

        def px(k):
            if marks.get(k):
                return marks[k]
            p = (proj.get("positions") or {}).get(k, {}).get("last_price")
            if p:
                return p
            for o in e.orders.values():
                if o["symbol"] == k and o.get("ref_price"):
                    return o["ref_price"]
            if raw_close.get(k):
                return raw_close[k]
            # 最后一路：ctx 日线（后复权，偏高）——懒加载整份 ctx，只在真需要时才读
            if not ctx_last:
                ctx_last.update(_last_close_from_ctx(asof))
            return ctx_last.get(k)

        missing = [k for k in syms if not px(k)]
        # 哪些标的的价来自 ctx 后复权兜底（口径偏差来源，读结果的人要知道）
        ctx_fallback = sorted(k for k in syms
                              if not marks.get(k)
                              and not (proj.get("positions") or {}).get(k, {}).get("last_price")
                              and not any(o["symbol"] == k and o.get("ref_price") for o in e.orders.values())
                              and not raw_close.get(k) and ctx_last.get(k))
        raw_used = sorted(k for k in syms if k in raw_close and not marks.get(k)
                          and not (proj.get("positions") or {}).get(k, {}).get("last_price")
                          and not any(o["symbol"] == k and o.get("ref_price") for o in e.orders.values()))

        # 基价**只快照一次**（a1de mail#4982 P1）：px() 里有一路是「挂单 ref_price」，而挂单
        # 在第一根 bar 撮合后会被按 scale 刷成 基价×scale → 第二根 bar 再走 ref_price 那路就
        # 变成 基价×scale²（实测 --scale 2.0 时 sh600028 11.96 → 23.92）。scale=1.0 不受影响，
        # 但压力口径的结论全错。循环外取一次，mk() 只读这份快照。
        base_px = {k: px(k) for k in syms}

        def mk(ts):
            bars = []
            for k in sorted(syms):
                v = base_px.get(k)
                if not v:
                    continue
                v2 = round(v * scale, 2)
                bars.append({"symbol": k, "ts": f"{day}T{ts}", "open": v2, "high": v2,
                             "low": v2, "close": v2, "volume": 6e6, "prev_close": v})
            return bars

        out = {"ledger": name, "day": day, "scale": scale, "asof": asof,
               "asof_source": asof_source, "present": present, "intraday_fed": fed,
               "syms": len(syms), "missing_marks": missing,
               "price_from_cache_bars": raw_used, "ctx_fallback_syms": ctx_fallback,
               "open_orders_before": len([o for o in e.orders.values()
                                          if o["state"] in ("open", "pending")])}
        min_cash = e.cash
        fills = 0
        neg_cash = False
        # 事件表 ts 是墙钟（now_cn），不是 bar 的日期；按「本账本已重放后的最大 id」截断更可靠
        sim_from_id = int(e.db.execute("select coalesce(max(id),0) from events").fetchone()[0])
        for ts in ("09:35:00", "15:00:00"):
            r = e.feed_bars(mk(ts))
            fills += int(r.get("fills") or 0)
            min_cash = min(min_cash, e.cash)
            if e.cash < -1e-6:
                neg_cash = True
        expired_inadequate = 0
        created = 0
        expired_other = 0
        for (t, p) in e.db.execute(
                "select type,payload from events where id>? and type in "
                "('ORDER_EXPIRED','ORDER_CREATED')", (sim_from_id,)):
            if t == "ORDER_CREATED":
                created += 1
                continue
            try:
                q = json.loads(p)
            except Exception:
                q = {}
            if q.get("reason") == "insufficient_cash":
                expired_inadequate += 1
            else:
                expired_other += 1
        # 结束时对目标的残余缺口（市值；整手取整残留不算缺口——按 lot 取整后比）
        lot = int(e.cfg.get("lot_size", 100))
        eq_end = e.equity()
        short_value = 0.0
        short_syms = []
        for t in e.current_target.get("targets", []):
            sym = t["symbol"]
            pxv = e.last_price(sym)
            if not pxv:
                continue
            w = float(t["weight"])
            # 与 engine._reconcile_target 完全同一把尺：want=int(round(w*eq/px))，
            # gap 再经 _tol_skipped / _lot_delta（因此「不足一手的取整残留」不算缺口）
            want = int(round(w * eq_end / pxv))
            have = (e.pos.get(sym) or {}).get("qty", 0)
            oh = sum(o["qty"] - o["filled"] for o in e.orders.values()
                     if o["symbol"] == sym and o["side"] == "buy"
                     and o["state"] == "open")
            gap = want - have - oh
            if gap <= 0:
                continue
            if e._tol_skipped(have, gap, pxv, w, eq_end):
                continue
            adjusted = e._lot_delta(sym, gap, cur=have, full_exit=(want <= 0))
            if adjusted <= 0:
                continue
            short_value += adjusted * pxv
            short_syms.append(sym)
        extra_syms = [s2 for s2 in e.pos if s2 not in
                      {t["symbol"] for t in e.current_target.get("targets", [])}]
        out.update({
            "cash_end": round(e.cash, 2),
            "short_value": round(short_value, 2),
            "short_syms": short_syms,
            "extra_syms": extra_syms,
            "min_cash": round(min_cash, 2),
            "negative_cash": neg_cash,
            "fills": fills,
            "orders_created": created,
            "insufficient_cash_expiries": expired_inadequate,
            "other_expiries": expired_other,
            "open_orders_after": len([o for o in e.orders.values()
                                      if o["state"] in ("open", "pending")]),
            "day_closed": e._day_closed,
            "snapshot_seq": e.snapshot_seq,
        })
        # ok 判据只看「真损失」：负现金 / 残留 open 单 / 缺 marks / 目标残余缺口>1.5% 权益
        out["ok"] = (not neg_cash and out["open_orders_after"] == 0
                     and not missing and short_value <= 0.015 * max(eq_end, 1.0))
        notes = []
        if not syms:
            # 没有任何 marks/持仓/目标/挂单 → 一根 bar 都喂不进，引擎的 day_closed 保持原值；
            # ok=True 但这一格是空账本噪声，读 day_closed 的人要知道（a1de mail#4789 订正②）。
            notes.append("空账本：无 bar 可喂，day_closed 保持原值（非异常）")
        if present is False:
            notes.append("退市账本(present=false)：实盘不再喂价，本行仅供历史对账；"
                         f"asof 取 e.trading_day={asof}（{asof_source}）")
        elif fed is False:
            notes.append("活跃但 registry 无 target_portfolio（空仓日）：实盘不喂价")
        elif present is None:
            notes.append("registry 无此信号（合成/未知账本）：实盘喂价状态未知")
        if notes:
            out["note"] = "；".join(notes)
        e.db.close()
        return out
    finally:
        shutil.rmtree(td, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="", help="只跑一个账本目录名（sig_xxx，可省 sig_ 前缀）")
    ap.add_argument("--scale", type=float, default=1.0, help="整体跳空系数（1.03=全涨 3%%）")
    ap.add_argument("--day", default="", help="预演日期 YYYY-MM-DD（缺省=下一交易日）")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    names = []
    if a.only:
        n = a.only if a.only.startswith("sig_") else "sig_" + a.only
        names = [n]
    else:
        names = sorted(os.path.basename(x) for x in
                       glob.glob(os.path.join(BASE, "state", "ledgers", "sig_*")))
    # mother 也算一个账本
    if not a.only:
        names = ["mother"] + names
    res = []
    for n in names:
        try:
            r = sim_one(n, None, a.scale, a.day or None)
        except Exception as exc:  # noqa: BLE001
            r = {"ledger": n, "error": f"{type(exc).__name__}: {exc}"[:200]}
        res.append(r)
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return
    bad = [r for r in res if r.get("error") or not r.get("ok")]
    for r in res:
        if r.get("error"):
            print(f"!! {r['ledger']}: {r['error']}")
            continue
        if r.get("present") is False:
            tag = " [retired]"
        elif r.get("intraday_fed") is False:
            tag = " [no-target]"
        elif r.get("intraday_fed") is None:
            tag = " [unknown]"
        else:
            tag = ""
        print(f"{'OK ' if r['ok'] else 'WARN'} {r['ledger']:<34}{tag} day={r['day']} "
              f"asof={r.get('asof')}({r.get('asof_source')}) "
              f"cash={r['cash_end']:.0f} min={r['min_cash']:.0f} fills={r['fills']} "
              f"created={r['orders_created']} open_after={r['open_orders_after']} "
              f"icash={r['insufficient_cash_expiries']} neg={r['negative_cash']} "
              f"miss={r['missing_marks']}"
              + (f" raw_px={len(r['price_from_cache_bars'])}" if r.get("price_from_cache_bars") else "")
              + (f" ctx_fallback={r['ctx_fallback_syms']}" if r.get("ctx_fallback_syms") else "")
              + (f"  # {r['note']}" if r.get("note") else ""))
    ok_rows = [r for r in res if not r.get("error")]
    fed = [r for r in ok_rows if r.get("intraday_fed")]
    retired = [r for r in ok_rows if r.get("present") is False]
    notarget = [r for r in ok_rows if r.get("present") is not False and r.get("intraday_fed") is False]
    unknown = [r for r in ok_rows if r.get("intraday_fed") is None]
    raw_fed = sum(len(r.get("price_from_cache_bars") or []) for r in fed)
    raw_fed_ledgers = sum(1 for r in fed if r.get("price_from_cache_bars"))
    fills_fed = sum(int(r.get("fills") or 0) for r in fed)
    created_fed = sum(int(r.get("orders_created") or 0) for r in fed)
    print(f"\n合计 {len(res)} 账本，异常 {len(bad)}；"
          f"实盘会喂 {len(fed)} 个引擎（fills {fills_fed} / created {created_fed}；"
          f"其中 {raw_fed_ledgers} 个账本有 raw 兜底槽位，合计 {raw_fed} 个）；"
          f"退市 {len(retired)}；活跃但无目标 {len(notarget)}；未知 {len(unknown)}")
    print("口径：退市/无目标账本实盘不会被喂 bar（core._intraday_engine_targets），"
          "它们的 fills/槽位不计入「实盘会喂」；asof 缺省取 e.trading_day，"
          "退市账本停在退市日（asof_source=trading_day），要统一口径用 --day/显式 asof。")


if __name__ == "__main__":
    main()
