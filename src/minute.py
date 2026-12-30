#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""百川「盘中实时执行」分钟行情层（司衡 a94c 施行，2026-12-30）。

方案：docs/EXECUTION_INTRADAY_PLAN.md §3。
数据源（只用公开免费接口，stdlib）:
  1) 新浪分钟K线（本机实测通；沪/深/北交所与指数均可）:
     https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData
        ?symbol=sh600519&scale=5&ma=no&datalen=60
     返回 [{day:"YYYY-MM-DD HH:MM:SS", open, high, low, close, volume, amount}, ...]
     scale=5 → 每日 48 根（首根 09:35，末根 15:00）；volume 单位=股
     （已实测：48 根 volume 求和 == d093 日线 volume；OHLC 与日线一致）。
  2) 东财分钟K线（方案 §3 实测源；本机当前网络 TLS 被断连，作备源，自动降级）:
     https://push2his.eastmoney.com/api/qt/stock/kline/get?...&klt=5&fqt=0
     f51 时间(HH:MM)、f52 开、f53 收、f54 高、f55 低、f56 量(手 ×100=股)、f57 额。
缓存：cache/minute/<date>/<sym>.json（原子写）。
"""
import json
import os
import threading
import urllib.request
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import common as C

_SINA_URL = ("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
             "?symbol={sym}&scale={scale}&ma=no&datalen={datalen}")
_EM_URL = ("https://push2his.eastmoney.com/api/qt/stock/kline/get?secid={secid}"
           "&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57,f58"
           "&klt={scale}&fqt=0&beg={beg}&end={end}&lmt={lmt}")
_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
       "Chrome/120.0 Safari/537.36")
_LOCK = threading.RLock()


def cache_dir(date):
    return os.path.join(C.BASE, "cache", "minute", date)


def cache_path(date, sym):
    return os.path.join(cache_dir(date), f"{sym.lower()}.json")


def _norm_hms(s):
    s = str(s or "").strip()[:8]
    if len(s) == 5:
        s += ":00"
    return s


def _parse_sina(rows, date):
    ded = {}
    for r in rows or []:
        day = str(r.get("day") or "")
        if not day.startswith(date) or len(day) < 16:
            continue
        try:
            ts = date + "T" + _norm_hms(day[11:])
            ded[ts] = {"ts": ts, "open": float(r["open"]), "high": float(r["high"]),
                       "low": float(r["low"]), "close": float(r["close"]),
                       "volume": float(r.get("volume") or 0.0)}
        except Exception:
            continue
    return [ded[k] for k in sorted(ded)]


def _parse_em(klines, date):
    ded = {}
    for line in klines or []:
        p = str(line).split(",")
        if len(p) < 7:
            continue
        try:
            ts = date + "T" + _norm_hms(p[0])
            ded[ts] = {"ts": ts, "open": float(p[1]), "close": float(p[2]),
                       "high": float(p[3]), "low": float(p[4]),
                       "volume": float(p[5]) * 100.0}
        except Exception:
            continue
    return [ded[k] for k in sorted(ded)]


def _http_json(url, timeout, retries):
    last = None
    for _ in range(max(1, int(retries) + 1)):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8")), None
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"[:160]
    return None, last


def _fetch_sina(sym, date, scale, timeout, retries):
    datalen = 300 if int(scale) <= 1 else 60
    url = _SINA_URL.format(sym=sym, scale=int(scale), datalen=datalen)
    j, err = _http_json(url, timeout, retries)
    if err:
        return None, err
    bars = _parse_sina(j if isinstance(j, list) else [], date)
    return bars, None


def _fetch_em(sym, date, scale, timeout, retries):
    code = sym[2:] if sym[:2] in ("sh", "sz", "bj") else sym
    secid = ("1." if sym.startswith("sh") else "0.") + code
    d = date.replace("-", "")
    url = _EM_URL.format(secid=secid, scale=int(scale), beg=d, end=d, lmt=300)
    j, err = _http_json(url, timeout, retries)
    if err:
        return None, err
    data = (j or {}).get("data") or {}
    bars = _parse_em(data.get("klines") or [], date)
    return bars, None


def fetch_minutes(sym, date, scale=5, timeout=10.0, retries=2, source="sina"):
    """拉取单标的某日分钟 bar（升序）。返回 (bars, source_used, error)。"""
    sym = sym.lower()
    order = ["sina", "eastmoney"] if source != "eastmoney" else ["eastmoney", "sina"]
    errs = []
    for src in order:
        try:
            if src == "sina":
                bars, err = _fetch_sina(sym, date, scale, timeout, retries)
            else:
                bars, err = _fetch_em(sym, date, scale, timeout, retries)
        except Exception as e:  # noqa: BLE001
            bars, err = None, f"{type(e).__name__}: {e}"[:120]
        if err:
            errs.append(f"{src}:{err}")
            continue
        return (bars or []), src, None
    return None, None, "; ".join(errs)[:300]


def read_cached(date, sym):
    d = C.read_json(cache_path(date, sym), None)
    if not isinstance(d, dict):
        return None
    bars = d.get("bars")
    return bars if isinstance(bars, list) else None


def load_minutes(symbols, date, scale=5, allow_net=True, force_refresh=False,
                 workers=4, timeout=10.0, retries=2, source="sina", need_min_ts=None):
    """读取当日分钟 map {sym: [bars]}。

    force_refresh=False 只用磁盘缓存（缺的标的不拉网）；
    force_refresh=True  对每个标的联网拉取（成功后写缓存）；
      若给了 need_min_ts（如 "YYYY-MM-DDTHH:MM:00"），则缓存里已有 >= need_min_ts 的
      分钟 bar 时直接用缓存不拉网（同一槽位只拉一次，避免每 tick 全量重抓）。
    返回 (map, meta) —— meta={fetched, failed, sources, errors}。
    """
    syms = sorted({str(s).lower() for s in symbols if s})
    out = {}
    fetched, failed, sources = 0, 0, {}
    errors = {}
    todo = []
    with _LOCK:
        if not force_refresh or not allow_net:
            for s in syms:
                b = read_cached(date, s)
                if b is not None:
                    out[s] = [x for x in b if str(x.get("ts", "")).startswith(date)]
            return out, {"fetched": 0, "failed": 0, "sources": {}, "errors": {},
                         "mode": "cache"}
        for s in syms:
            b = read_cached(date, s)
            if b is not None and need_min_ts:
                bb = [x for x in b if str(x.get("ts", "")).startswith(date)]
                if bb and str(bb[-1].get("ts", "")) >= need_min_ts:
                    out[s] = bb
                    continue
            todo.append(s)

    def _one(s):
        bars, src, err = fetch_minutes(s, date, scale=scale, timeout=timeout,
                                       retries=retries, source=source)
        return s, bars, src, err

    nw = max(1, int(workers))
    with ThreadPoolExecutor(max_workers=nw) as ex:
        for s, bars, src, err in ex.map(_one, todo):
            if bars is None:
                failed += 1
                errors[s] = err or "fetch_failed"
                cached = read_cached(date, s)
                if cached is not None:
                    out[s] = [x for x in cached if str(x.get("ts", "")).startswith(date)]
                continue
            fetched += 1
            sources[src] = sources.get(src, 0) + 1
            out[s] = bars
            try:
                C.atomic_write_json(cache_path(date, s), {
                    "symbol": s, "date": date, "scale": int(scale), "source": src,
                    "fetched_at": C.now_bj().isoformat(),
                    "bars": bars})
            except Exception as e:  # noqa: BLE001
                errors[s] = f"cache_write:{type(e).__name__}: {e}"[:120]
    return out, {"fetched": fetched, "failed": failed, "sources": sources,
                 "errors": errors, "mode": "net"}


def validate_against_daily(date, syms=None):
    """收盘后核对：分钟最后一根 close 与日线 raw close 一致（差 ≤ 1 tick）。只读。

    返回 {"date","checked","mismatch","examples"}。
    """
    import market as M
    if syms is None:
        syms = [f[:-5] for f in os.listdir(cache_dir(date)) if f.endswith(".json")] \
            if os.path.isdir(cache_dir(date)) else []
    checked, bad = 0, []
    for s in sorted(set(str(x).lower() for x in syms)):
        bars = read_cached(date, s)
        if not bars:
            continue
        loc = M.load_local_bars(s)
        rb = loc.get(date)
        if not rb:
            continue
        checked += 1
        c = float(bars[-1]["close"])
        rc = float(rb["close"])
        if abs(c - rc) > max(0.011, 0.0005 * abs(rc)):
            bad.append({"symbol": s, "minute_close": c, "daily_close": rc})
    return {"date": date, "checked": checked, "mismatch": len(bad), "examples": bad[:5]}
