#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stock-live 基本面与估值自有缓存日更（走本机独立 arena_data:9560，不依赖任何老容器进程）。

每天北京时间 16:05 后自动在后台跑一次（也可手动 python3 fund_refresh.py 触发）：
- cache/val/<sym>.json         <- /valuation_history（写 {"count","rows"} 与原格式一致）
- cache/forecast/<sym>.json    <- /forecast（写 list[dict] 与原格式一致）
- cache/fundamentals/<sym>.json<- /fundamentals（写 list[dict]，点时由 build_ctx 按 NOTICE_DATE < asof 过滤）
全部原子写，失败保留旧缓存并记录。
"""
import json
import os
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import common as C
import market as M

REFRESH_STATE = os.path.join(C.BASE, "state", "fund_refresh.json")
RUNNING = threading.Lock()


def _get_json(url, timeout=30):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def refresh_one(sym, base_url):
    res = {"symbol": sym}
    code = sym.split(".")[0] if "." in sym else M.split_symbol(sym)[1]
    # 1) valuation_history：近 800 天足够回看 250 日估值
    try:
        from datetime import datetime, timedelta
        end = C.today_bj()
        start = (datetime.strptime(end, "%Y-%m-%d") - timedelta(days=800)).strftime("%Y-%m-%d")
        u = f"{base_url}/valuation_history?symbol={sym}&start={start}&end={end}&limit=5000"
        j = _get_json(u, timeout=40)
        rows = ((j.get("data") or {}).get("rows")) or []
        if rows:
            rows = sorted(rows, key=lambda r: r.get("date") or "")
            C.atomic_write_json(os.path.join(C.BASE, "cache", "val", f"{sym}.json"),
                                {"count": len(rows), "rows": rows})
            res["val_n"] = len(rows)
    except Exception as e:
        res["val_err"] = str(e)[:100]
    # 2) forecast
    try:
        u = f"{base_url}/forecast?symbol={sym}&limit=12"
        j = _get_json(u, timeout=30)
        data = j.get("data")
        if isinstance(data, list) and data:
            C.atomic_write_json(os.path.join(C.BASE, "cache", "forecast", f"{sym}.json"), data)
            res["fc_n"] = len(data)
    except Exception as e:
        res["fc_err"] = str(e)[:100]
    # 3) fundamentals（原始列表）
    try:
        os.makedirs(os.path.join(C.BASE, "cache", "fundamentals"), exist_ok=True)
        u = f"{base_url}/fundamentals?symbol={sym}&limit=12"
        j = _get_json(u, timeout=30)
        data = j.get("data")
        if isinstance(data, list) and data:
            C.atomic_write_json(os.path.join(C.BASE, "cache", "fundamentals", f"{sym}.json"), data)
            res["fund_n"] = len(data)
    except Exception as e:
        res["fund_err"] = str(e)[:100]
    return res


def refresh_all(force=False, asof=None):
    if not RUNNING.acquire(blocking=False):
        return {"ok": False, "busy": True}
    try:
        st = C.read_json(REFRESH_STATE, {}) or {}
        today = C.today_bj()
        if not force and st.get("last_date") == today:
            return {"ok": True, "skipped": True}
        cfg = C.load_config()
        base_url = cfg["data"]["arena_data_url"]
        # 初次日更保留今日 universe；结算后可显式传已结算 asof 再刷一次。
        # last_asof 是本次实际 universe 口径，不再永久沿用首次运行的旧日期。
        asof = asof or st.get("last_asof") or today
        u = M.universe_asof(asof, cfg) or M.universe_asof("9999-12-31", cfg)
        t0 = time.time()
        out = []
        with ThreadPoolExecutor(max_workers=8) as ex:
            for r in ex.map(lambda s: refresh_one(s, base_url), u):
                out.append(r)
        ok_n = sum(1 for r in out if r.get("val_n") or r.get("fc_n"))
        C.atomic_write_json(REFRESH_STATE, {"last_date": today, "last_asof": asof,
                                            "n_symbols": len(u), "n_ok": ok_n,
                                            "duration_s": round(time.time() - t0, 1),
                                            "at": C.now_bj().strftime("%Y-%m-%d %H:%M:%S")})
        return {"ok": True, "n_symbols": len(u), "n_ok": ok_n}
    finally:
        RUNNING.release()


def load_fundamentals_pit(asof):
    """点时基本面：NOTICE_DATE < asof 的报告期行（升序 REPORTDATE，最新在后；每股最多 12 期）。"""
    out = {}
    import glob
    for fp in glob.glob(os.path.join(C.BASE, "cache", "fundamentals", "*.json")):
        sym = os.path.basename(fp)[:-5].lower()
        rows = C.read_json(fp, []) or []
        if not isinstance(rows, list):
            continue
        pit = []
        for r in rows:
            nd = str(r.get("NOTICE_DATE") or r.get("REPORTDATE") or "")[:10]
            if nd and nd < asof:
                pit.append(r)
        pit.sort(key=lambda r: str(r.get("REPORTDATE") or "")[:10])
        if pit:
            out[sym] = pit[-12:]
    return out


if __name__ == "__main__":
    print(refresh_all(force=True))
