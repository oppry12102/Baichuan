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
    if source == "mkt":
        order = ["mkt"]
    else:
        order = ["sina", "eastmoney"] if source != "eastmoney" else ["eastmoney", "sina"]
    errs = []
    for src in order:
        try:
            if src == "sina":
                bars, err = _fetch_sina(sym, date, scale, timeout, retries)
            elif src == "mkt":
                bars, err = _fetch_mkt(sym, date, scale, timeout, retries)
            else:
                bars, err = _fetch_em(sym, date, scale, timeout, retries)
        except Exception as e:  # noqa: BLE001
            bars, err = None, f"{type(e).__name__}: {e}"[:120]
        if err:
            errs.append(f"{src}:{err}")
            continue
        if not bars:
            errs.append(f"{src}:empty_{date}")
            continue
        return bars, src, None
    return None, None, "; ".join(errs)[:300]



def _mkt_symbol(sym):
    if sym[:2] not in ("sh", "sz", "bj") or len(sym) != 8:
        raise ValueError(f"unknown symbol: {sym}")
    return f"{sym[2:]}.{sym[:2].upper()}"


def _fetch_mkt(sym, date, scale, timeout, retries):
    cfg = C.load_config()
    base = cfg["data"]["mkt_url"].rsplit("/kline/daily", 1)[0]
    q = urllib.parse.urlencode({"symbol": _mkt_symbol(sym), "interval": int(scale),
                                "date": date, "limit": 300,
                                "token": C.load_tokens().get("mkt", "")})
    j, err = _http_json(base + "/kline/minute?" + q, timeout, retries)
    if err:
        return None, err
    ded = {}
    for r in (j or {}).get("rows") or []:
        raw_ts = str(r.get("ts") or "")
        if not raw_ts.startswith(date):
            continue
        try:
            hms = raw_ts[11:19] if len(raw_ts) >= 19 else raw_ts[11:16] + ":00"
            ts = date + "T" + hms
            ded[ts] = {"ts": ts, "open": float(r["open"]), "high": float(r["high"]),
                       "low": float(r["low"]), "close": float(r["close"]),
                       "volume": float(r.get("volume") or 0)}
        except (TypeError, ValueError, KeyError):
            continue
    return [ded[k] for k in sorted(ded)], None


def _parse_mkt_pool(doc, date, scale):
    """接受 v0.29 rows/items/symbols 等列表包装，返回可补槽标的集合。"""
    rows = doc.get("rows") or doc.get("items") or doc.get("symbols") or doc.get("pool") or []
    if isinstance(rows, dict):
        rows = [{"symbol": k, **(v if isinstance(v, dict) else {})} for k, v in rows.items()]
    out = set()
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict):
            continue
        raw = str(r.get("symbol") or r.get("sym") or r.get("code") or "").lower().replace(".", "")
        if len(raw) == 8 and raw[:2] in ("sh", "sz", "bj"):
            sym = raw
        elif len(raw) == 8 and raw[-2:] in ("sh", "sz", "bj"):
            sym = raw[-2:] + raw[:6]
        else:
            continue
        iv = r.get(str(scale), r.get("intervals", {}).get(str(scale)) if isinstance(r.get("intervals"), dict) else None)
        if isinstance(iv, dict):
            last = str(iv.get("last_ts") or iv.get("last_update_at") or "")
            if last.startswith(date):
                out.add(sym)
        elif iv:
            out.add(sym)
    return out


def mkt_minute_candidates(symbols, date, scale, timeout=3, retries=0):
    """分钟池探测失败时保守允许单票备源，由 date/15:00 实际行决定可用性。"""
    cfg = C.load_config()
    base = cfg["data"]["mkt_url"].rsplit("/kline/daily", 1)[0]
    q = urllib.parse.urlencode({"token": C.load_tokens().get("mkt", "")})
    j, err = _http_json(base + "/minute_pool?" + q, timeout, retries)
    if err:
        return set(str(s).lower() for s in symbols), err
    pool = _parse_mkt_pool(j, date, scale)
    return pool & set(str(s).lower() for s in symbols), None


def _merge_sina_mkt(sina, mkt):
    """新浪已有槽不覆盖；mkt 只补缺失 ts，来源逐槽可审计。"""
    sm = {str(b.get("ts")): dict(b, src="sina") for b in (sina or [])}
    filled = []
    for b in mkt or []:
        ts = str(b.get("ts"))
        if ts not in sm:
            sm[ts] = dict(b, src="mkt")
            filled.append(ts)
    return [sm[k] for k in sorted(sm)], filled


def close_confirmation_meta(date, sym):
    doc = C.read_json(cache_path(date, sym), {}) or {}
    return {"close_confirmed_at": doc.get("close_confirmed_at"),
            "close_source": doc.get("close_source") or doc.get("source"),
            "close_correction": doc.get("close_correction")}


CLOSE_ALIGN_TOL = 0.005   # 半 tick：分钟价到分，官方日线 close 是结算权威，≥半 tick 即对齐
CLOSE_CONFIRM_REASON = "sina_15:00_unsettled_auction"
OFFICIAL_DAILY_SRCS = ("mkt", "d093")   # 结算权威日线来源


def is_official_daily_bar(bar):
    """是否官方日线权威（mkt/d093）。

    a1de mail#2417：15:05 时 mkt EOD 批量（约 16:25）与 d093 当日行（约 16:32）尚未入库，
    ensure_bars 走 A24 新浪兜底 sina_daily_from_minutes 读到的正是同一份旧分钟缓存——
    拿它当「官方」会把 15:05 重抓的真值反向校回 15:00:0x 的陈旧值
    （close_correction.official_source="sina"、volume_aligned 恒 False）。
    新浪聚合/无来源标识的日线只作参考，不是结算权威 → 不校正。
    """
    if not isinstance(bar, dict):
        return False
    return str(bar.get("src") or "").strip().lower() in OFFICIAL_DAILY_SRCS


def refresh_close_minutes(symbols, date, scale=5, timeout=10, retries=2,
                          workers=4, daily_map=None):
    """15:05+ 收盘确认：重抓新浪末根；仍异常时用 mkt 官方日线校正。

    校正以官方日线为权威（观澜 a1de mail#2323 复核建议）：close 差 ≥ 半 tick（0.005）即对齐全额，
    不做阈值式部分校正（部分校正会把反向的小偏差留下、比不校更偏）；
    同一根 15:00 bar 的集合竞价量（官方全日 volume − 前序分钟量和）与区间也一并校齐，
    否则 close 落在 [low, high] 外、成交量偏小（实测中位仅官方残余量的 1/2.4）。
    原始值写入 close_correction，绝不无痕覆盖。返回全部已确认末根，
    corrections 单独标出需同 ts 校正者；已日切账本由 _day_closed 门挡住。
    """
    out, corrections, meta = {}, {}, {"confirmed": 0, "failed": 0, "sources": {},
                                      "errors": {}, "cache_fallback": []}
    def _one(sym):
        bars, src, err = fetch_minutes(sym, date, scale=scale, timeout=timeout,
                                       retries=retries, source="sina")
        if bars is None:
            # 观澜 a1de mail#2546 残留A：15:05 重抓失败绝不回退盖章。旧代码把 15:00:0x 写下的
            # 未收口旧缓存末根当作「已确认」盖 close_confirmed_at/close_source=sina 并喂进引擎，
            # 让陈旧值写进不可变 DAY_SNAPSHOT 且无任何失败痕迹。失败就报 failed + errors，
            # 由调用方推迟到官方日线（settle 的 intraday_partial_close）补喂。
            cached = read_cached(date, sym) or []
            return sym, None, {"error": err or "no_minutes",
                               "cache_fallback": bool(cached)}
        if not bars:
            return sym, None, {"error": "no_minutes"}
        last = bars[-1]
        if str(last.get("ts")) != date + "T15:00:00":
            return sym, None, {"error": "missing_15:00"}
        confirmed = dict(last)
        confirmed["src"] = src or "sina"
        correction = None
        official = (daily_map or {}).get(sym, {}).get(date)
        if official and not is_official_daily_bar(official):
            # 非官方（新浪分钟聚合 / 无 src）不是结算权威：不得反向覆盖 15:05 重抓值
            meta.setdefault("non_official_ignored", {})[sym] = str(official.get("src") or "")
            official = None
        if official and official.get("close") is not None:
            c0, c1 = float(last["close"]), float(official["close"])
            v0 = float(last.get("volume") or 0)
            ov = official.get("volume")
            prev_vol = sum(float(b.get("volume") or 0) for b in bars[:-1])
            auction_vol = (float(ov) - prev_vol) if ov is not None else None
            close_fix = abs(c1 - c0) >= CLOSE_ALIGN_TOL
            # 集合竞价量只增不减：残余量应 ≥ 已抓末根量；否则来源口径异常，保留原值只留痕。
            vol_fix = bool(auction_vol is not None and auction_vol > v0 + 1.0)
            if close_fix or vol_fix:
                correction = {"symbol": sym, "date": date, "raw_sina_close": c0,
                              "official_close": c1, "official_source": official.get("src", "mkt"),
                              "raw_sina_volume": v0,
                              "official_volume": float(ov) if ov is not None else None,
                              "close_aligned": close_fix, "volume_aligned": vol_fix,
                              "raw_high": float(last.get("high")), "raw_low": float(last.get("low")),
                              "reason": CLOSE_CONFIRM_REASON}
                if close_fix:
                    confirmed.update(close=c1, src=official.get("src") or "mkt")
                    # 官方 close 可落在未收口末根 [low, high] 之外；校后 bar 必须自洽。
                    confirmed["high"] = max(float(last.get("high")), c1)
                    confirmed["low"] = min(float(last.get("low")), c1)
                if vol_fix:
                    correction["aligned_volume"] = auction_vol
                    confirmed["volume"] = auction_vol
        return sym, confirmed, correction
    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as ex:
        for sym, last, correction in ex.map(_one, sorted(set(symbols))):
            if last is None:
                meta["failed"] += 1
                einfo = correction or {}
                meta["errors"][sym] = str(einfo.get("error") or "failed")[:160]
                if einfo.get("cache_fallback"):
                    meta["cache_fallback"].append(sym)
                # 失败留痕（不写 close_confirmed_at）：缓存文件只记失败标记，末根与 close_source 不动。
                # a1de mail#2634 E：整日无分钟缓存的标的（如 12-31 那 5 只）此前无文件可写 →
                # 失败不可见（summary n_failed=0）。现在也建一份「只有失败戳、bars=[]」的占位
                # 缓存文件，使 n_failed/failed_symbols 能如实列出（bars=[] 等同无分钟数据）。
                try:
                    fdoc = C.read_json(cache_path(date, sym), {}) or {}
                    if not isinstance(fdoc, dict):
                        fdoc = {}
                    if not fdoc:
                        fdoc = {"symbol": sym, "date": date, "scale": int(scale),
                                "source": "sina", "bars": []}
                    fdoc["close_confirm_failed_at"] = C.now_bj().isoformat()
                    fdoc["close_confirm_error"] = meta["errors"][sym]
                    C.atomic_write_json(cache_path(date, sym), fdoc)
                except Exception:  # noqa: BLE001
                    pass
                continue
            meta["confirmed"] += 1
            src = last.get("src") or "sina"
            meta["sources"][src] = meta["sources"].get(src, 0) + 1
            out[sym] = last
            if correction:
                corrections[sym] = correction
            # 即使无需校正也更新抓取时刻与来源；bars 的历史槽不覆盖。
            doc = C.read_json(cache_path(date, sym), {}) or {}
            cached = {str(b.get("ts")): dict(b) for b in doc.get("bars") or []}
            if str(last["ts"]) in cached:
                merged = dict(cached[str(last["ts"])])
                merged.update(last)
                cached[str(last["ts"])] = merged
            else:
                cached[str(last["ts"])] = last
            doc.update({"symbol": sym, "date": date, "scale": int(scale),
                        "bars": [cached[k] for k in sorted(cached)],
                        "close_confirmed_at": C.now_bj().isoformat(),
                        "close_source": last.get("src") or "sina"})
            # 后续重抓成功：清掉之前的失败戳（否则文件里 confirmed+failed 并存，误导读文件的人）。
            doc.pop("close_confirm_failed_at", None)
            doc.pop("close_confirm_error", None)
            if correction:
                doc["close_correction"] = correction
            C.atomic_write_json(cache_path(date, sym), doc)
    meta["corrections"] = corrections
    return out, meta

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
    mkt_pool = set()
    mkt_probe_error = None
    if todo:
        ex_cfg = C.load_config().get("execution", {})
        if ex_cfg.get("mkt_minute_fallback", True):
            mkt_pool, mkt_probe_error = mkt_minute_candidates(todo, date, scale, timeout=3, retries=0)
    with ThreadPoolExecutor(max_workers=nw) as ex:
        for s, bars, src, err in ex.map(_one, todo):
            if bars is None:
                if s in mkt_pool:
                    mb, me = _fetch_mkt(s, date, scale, timeout, retries)
                    if mb:
                        bars, src, err = mb, "mkt", None
                if bars is None:
                    failed += 1
                    errors[s] = err or "fetch_failed"
                    cached = read_cached(date, s)
                    if cached is not None:
                        out[s] = [x for x in cached if str(x.get("ts", "")).startswith(date)]
                    continue
            filled = []
            cached_before = read_cached(date, s) or []
            # 拉网路径 cached_before 通常为空；以收盘末根或已有缓存的槽位缺口为准。
            missing_slot = any(str(b.get("ts")) not in {str(x.get("ts")) for x in bars}
                               for b in cached_before)
            close_missing = (bool(need_min_ts and str(need_min_ts)[11:19] >= "15:00:00")
                             and (not bars or str(bars[-1].get("ts")) < str(need_min_ts)))
            if src == "sina" and s in mkt_pool and (missing_slot or close_missing):
                mb, me = _fetch_mkt(s, date, scale, timeout, 0)
                if mb:
                    bars, filled = _merge_sina_mkt(bars, mb)
            fetched += 1
            sources[src] = sources.get(src, 0) + 1
            out[s] = bars
            try:
                C.atomic_write_json(cache_path(date, s), {
                    "symbol": s, "date": date, "scale": int(scale), "source": src,
                    "sources_by_ts": {b["ts"]: b.get("src", src) for b in bars},
                    "mkt_filled_ts": filled,
                    "fetched_at": C.now_bj().isoformat(),
                    "bars": bars})
            except Exception as e:  # noqa: BLE001
                errors[s] = f"cache_write:{type(e).__name__}: {e}"[:120]
    return out, {"fetched": fetched, "failed": failed, "sources": sources,
                 "errors": errors, "mode": "net", "mkt_pool_candidates": len(mkt_pool),
                 "mkt_pool_error": mkt_probe_error}


def validate_against_daily(date, syms=None):
    """收盘后核对：分钟最后一根 close 与官方日线 raw close 一致（差 < 半 tick）。只读。

    只与 mkt/d093 官方日线比较（a1de mail#2417）：cache/bars 当日行若是新浪分钟聚合，
    拿它比等于分钟缓存自证（且可能是确认前的陈旧值），跳过并计 skipped_non_official。
    返回 {"date","checked","mismatch","skipped_non_official","examples"}。
    """
    import market as M
    if syms is None:
        syms = [f[:-5] for f in os.listdir(cache_dir(date)) if f.endswith(".json")] \
            if os.path.isdir(cache_dir(date)) else []
    checked, bad, skipped = 0, [], 0
    for s in sorted(set(str(x).lower() for x in syms)):
        bars = read_cached(date, s)
        if not bars:
            continue
        loc = M.load_local_bars(s)
        rb = loc.get(date)
        if not rb:
            continue
        if not is_official_daily_bar(rb):
            skipped += 1
            continue
        checked += 1
        c = float(bars[-1]["close"])
        rc = float(rb["close"])
        if abs(c - rc) >= CLOSE_ALIGN_TOL:
            bad.append({"symbol": s, "minute_close": c, "daily_close": rc})
    return {"date": date, "checked": checked, "mismatch": len(bad),
            "skipped_non_official": skipped, "examples": bad[:5]}

def close_confirmation_summary(date, syms=None):
    """当日收盘确认汇总（只读，供 sources_health 审计与 15:05 验收）。

    只统计带 close_confirmed_at 的分钟缓存（A22 之后日才有）；历史日（如 12-31 无确认戳）
    返回 n_confirmed=0，不会被误读成「确认失败」。official_source 只应出现 mkt/d093
    （出现 sina 即自指回归，a1de mail#2417 机读冒烟）。
    """
    d = cache_dir(date)
    if syms is None:
        syms = [f[:-5] for f in os.listdir(d) if f.endswith(".json")] if os.path.isdir(d) else []
    confirmed = 0
    corrected = 0
    close_aligned = 0
    volume_aligned = 0
    n_failed = 0
    n_cache_fallback = 0
    failed_syms = []
    official_sources = {}
    non_official_sources = {}
    close_sources = {}
    for s in sorted(set(str(x).lower() for x in syms)):
        doc = C.read_json(cache_path(date, s), None)
        if not isinstance(doc, dict):
            continue
        if not doc.get("close_confirmed_at"):
            if doc.get("close_confirm_failed_at"):
                n_failed += 1
                failed_syms.append(s)
            continue
        # a1de mail#2546：close_source=='cache' 是「读旧缓存盖章」，不算确认。
        csrc = str(doc.get("close_source") or doc.get("source") or "sina").lower()
        close_sources[csrc] = close_sources.get(csrc, 0) + 1
        if csrc == "cache":
            n_cache_fallback += 1
            continue
        confirmed += 1
        cc = doc.get("close_correction") or None
        if not cc:
            continue
        corrected += 1
        if cc.get("close_aligned"):
            close_aligned += 1
        if cc.get("volume_aligned"):
            volume_aligned += 1
        src = str(cc.get("official_source") or "").lower()
        if src in OFFICIAL_DAILY_SRCS:
            official_sources[src] = official_sources.get(src, 0) + 1
        else:
            non_official_sources[src or "none"] = non_official_sources.get(src or "none", 0) + 1
    out = {"date": date, "n_confirmed": confirmed, "n_corrected": corrected,
           "close_aligned": close_aligned, "volume_aligned": volume_aligned,
           "n_failed": n_failed, "failed_symbols": failed_syms[:40],
           "n_cache_fallback": n_cache_fallback,
           "official_sources": official_sources,
           "non_official_official_source": non_official_sources,
           "self_referential": bool(non_official_sources),
           "close_source": close_sources}
    if confirmed:
        v = validate_against_daily(date, syms)
        out["validate"] = {k: v[k] for k in ("checked", "mismatch", "skipped_non_official")}
        out["validate"]["examples"] = v.get("examples") or []
    return out
