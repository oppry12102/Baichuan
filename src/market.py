#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stock-live 独立行情与 ctx 数据层。

原则：
- 自有按标的→{date: bar} 字典缓存（cache/bars/<sym>.json），原子写；绝不信任文件名日期。
- 主源 d093 直连（limit=10000 防截尾），备腿 mkt（注意 mkt rows 可能乱序，一律按 ts 排序）；
  本地已有且覆盖到目标日时只做增量尾部重叠 12 天更新，同一 (symbol, end) 进程内只拉一次
  （停牌股不会反复打远端）。
- 公司行动用 arena_actions 官方实现：本地 cache/actions 多表合并（validated 优先），
  缺表或新 asof 首次才联网刷新并写自有缓存；复权视图用官方 adjusted_view（分红再投资口径）。
- ctx 契约与 factor-lab evaluate.py 对齐：
    ctx = {
      "asof": "YYYY-MM-DD",
      "universe": [sym, ...],           # 不含指数基准
      "bars": {sym: [{ts, open, high, low, close, volume, prev_close, amount}, ...],  # 含 sh000300 基准
               ...},
      "valuation": {sym: {"pe_ttm": ..., "mcap": ...}},   # 严格 < asof 最近估值快照
      "horizon_days": int,              # 调用方/信号 meta 可覆盖
      "params": dict,
    }
"""
import bisect
import glob
import json
import os
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import common as C

_LOCK = threading.RLock()
_BARS_MEM = {}            # sym -> {date: bar}
_BARS_STAT = {}           # sym -> (mtime_ns, size), external-writer invalidation
_VAL_CACHE = {}           # sym -> (dates_list, pe_list, mcap_list)
_VAL_STAT = {}            # sym -> (mtime_ns, size), refresh-aware valuation cache
_FETCHED_TAIL = set()     # (sym, end) 本进程已拉过尾部


def split_symbol(symbol):
    s = str(symbol).lower().replace(".", "").strip()
    if s.startswith(("sh", "sz", "bj")) and len(s) == 8:
        return s[:2], s[2:]
    if s.isdigit() and len(s) == 6:
        m = "sh" if s.startswith(("6", "9")) else ("bj" if s.startswith(("4", "8")) else "sz")
        return m, s
    raise ValueError(f"symbol 形态不认识: {symbol}")


def _bars_path(sym):
    return os.path.join(C.BASE, "cache", "bars", f"{sym.lower()}.json")


def load_local_bars(sym, use_mem=True):
    sym = sym.lower()
    with _LOCK:
        path = _bars_path(sym)
        try:
            st = os.stat(path)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            sig = None
        if use_mem and sym in _BARS_MEM and _BARS_STAT.get(sym) == sig:
            return _BARS_MEM[sym]
        d = C.read_json(path, None) or {}
        bars = d.get("bars") or {}
        _BARS_MEM[sym] = bars
        _BARS_STAT[sym] = sig
        return bars


def save_local_bars(sym, bars):
    sym = sym.lower()
    with _LOCK:
        path = _bars_path(sym)
        C.atomic_write_json(path, {"symbol": sym, "bars": bars})
        _BARS_MEM[sym] = bars
        try:
            st = os.stat(path)
            _BARS_STAT[sym] = (st.st_mtime_ns, st.st_size)
        except OSError:
            _BARS_STAT[sym] = None


def _norm_rows(rows, start, end):
    out = {}
    prev_close = None
    cleaned = []
    for r in sorted(rows or [], key=lambda x: str(x.get("ts") or x.get("date") or "")[:10]):
        ts = str(r.get("ts") or r.get("date") or "")[:10]
        if not (start <= ts <= end):
            continue
        try:
            o, c = float(r.get("open")), float(r.get("close"))
            if o <= 0 or c <= 0:
                continue
            h = float(r.get("high") or max(o, c))
            lo = float(r.get("low") or min(o, c))
            v = float(r.get("volume") or 0)
            pc = r.get("preclose") or r.get("prev_close")
            pc = float(pc) if pc else prev_close
            amt = r.get("amount")
            b = {"ts": ts, "open": o, "high": h, "low": lo, "close": c, "volume": v,
                 "prev_close": pc, "amount": float(amt) if amt is not None else None}
            cleaned.append(b)
            prev_close = c
        except Exception:
            continue
    # 补全 prev_close 链（首根保留原 preclose）
    for i, b in enumerate(cleaned):
        if i > 0 and not b.get("prev_close"):
            b["prev_close"] = cleaned[i - 1]["close"]
        out[b["ts"]] = b
    return out


def fetch_remote(sym, start, end, cfg=None, timeout=20):
    """按日期并集取 d093 + mkt，重叠日期 d093 优先。

    d093 返回非空但最后一根仍早于 end 时，不能把它当成功直接返回：供应商当天
    发布会迟到，而 mkt 可能已经有新日线（2026-12-31 16:29 实测）。只有尾部有缺口
    才访问备源；d093 完整覆盖时与原路径相同。两源同日的 OHLC 若不同，仍保留 d093。
    """
    cfg = cfg or C.load_config()
    toks = C.load_tokens()
    mkt, code = split_symbol(sym)
    q = urllib.parse.urlencode({
        "market": mkt, "code": code, "freq": "1d", "start": start, "end": end,
        "limit": 10000, "token": toks.get("d093", ""),
    })
    url = cfg["data"]["d093_url"] + "?" + q
    primary = {}
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                j = json.loads(resp.read().decode("utf-8"))
            primary = _norm_rows(j.get("data") or [], start, end)
            if primary:
                break
        except Exception:
            time.sleep(0.4 * attempt)
    # 最新一根 == end 才视为尾部完整。end 是节假日时也会查备源并集，随后 complete_asof
    # 仍按真实交易日取 max，不会虚构交易日。
    if primary and max(primary) >= end:
        return primary, "d093"

    q2 = urllib.parse.urlencode({
        "symbol": f"{code}.{mkt.upper()}", "start": start, "end": end,
        "limit": 10000, "token": toks.get("mkt", ""),
    })
    secondary = {}
    try:
        with urllib.request.urlopen(cfg["data"]["mkt_url"] + "?" + q2, timeout=timeout) as resp:
            j = json.loads(resp.read().decode("utf-8"))
        secondary = _norm_rows(j.get("rows") or [], start, end)
    except Exception:
        pass
    if secondary:
        merged = dict(secondary)
        merged.update(primary)       # 同日 d093 优先；缺尾由 mkt 补齐
        src = "d093+mkt" if primary else "mkt"
        return merged, src
    if primary:
        return primary, "d093"
    return {}, "none"


def _fetch_log():
    return C.read_json(os.path.join(C.BASE, "state", "bars_fetch_log.json"), {}) or {}


def _save_fetch_log(log):
    C.atomic_write_json(os.path.join(C.BASE, "state", "bars_fetch_log.json"), log)


def _update_one_symbol(sym, need_start, end, cfg, force=False, allow_net=True, fetch_log=None):
    local = dict(load_local_bars(sym))
    flog = fetch_log if fetch_log is not None else _fetch_log()
    req_start = None
    if not local:
        req_start = need_start
    elif min(local) > need_start:
        req_start = need_start
    else:
        last_d = max(local)
        if last_d < end:
            dt = datetime.strptime(last_d, "%Y-%m-%d") - timedelta(days=12)
            req_start = max(need_start, dt.strftime("%Y-%m-%d"))
    already_logged = flog.get(sym, {}).get("end") == end and \
        (time.time() - float(flog.get(sym, {}).get("ts", 0))) < 12 * 3600
    if req_start and allow_net and not (already_logged and not force):
        if force or (sym, end) not in _FETCHED_TAIL:
            new_bars, src = fetch_remote(sym, req_start, end, cfg)
            _FETCHED_TAIL.add((sym, end))
            flog[sym] = {"end": end, "ts": time.time(), "src": src}
            if new_bars:
                for k, v in new_bars.items():
                    if req_start <= k <= end:
                        local[k] = v
                keys = sorted(local.keys())
                for i, k in enumerate(keys):
                    if i > 0:
                        local[k]["prev_close"] = local[keys[i - 1]]["close"]
                save_local_bars(sym, local)
    return sym, local


def ensure_bars(symbols, need_start, end, cfg=None, force=False, allow_net=True):
    cfg = cfg or C.load_config()
    syms = sorted({str(s).lower() for s in symbols if s})
    out = {}
    workers = int(cfg["data"].get("fetch_workers", 24))
    flog = _fetch_log()
    flog_lock = threading.Lock()

    def _wrap(s):
        # 每线程内修改共享 flog dict 键（各线程操作不同 symbol 键，GIL 下安全）
        return _update_one_symbol(s, need_start, end, cfg, force, allow_net, fetch_log=flog)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for s, loc in ex.map(_wrap, syms):
            out[s] = loc
    # 持久化取数记录（只更新本批 syms 对应键，避免覆盖其它并发写入）
    disk_log = _fetch_log()
    for s in syms:
        if s in flog:
            disk_log[s] = flog[s]
    _save_fetch_log(disk_log)
    return out


def latest_index_info(cfg=None):
    """直接查远端沪深300最近 25 天日线（不依赖本地缓存新鲜度），返回 {dates, bars, source}。"""
    cfg = cfg or C.load_config()
    today = C.today_bj()
    start = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=40)).strftime("%Y-%m-%d")
    bars, src = fetch_remote("sh000300", start, today, cfg, timeout=12)
    if not bars:
        loc = load_local_bars("sh000300")
        keys = sorted(k for k in loc if k <= today)
        bars = {k: loc[k] for k in keys[-30:]}
        src = "local_cache"
    return {"dates": sorted(bars.keys()), "bars": bars, "source": src}


def complete_asof(cfg=None):
    """最近已收盘完整交易日：d < 今日，或 d == 今日且北京时间 >= eod_ready_hms。"""
    cfg = cfg or C.load_config()
    info = latest_index_info(cfg)
    today = C.today_bj()
    hms = C.now_bj().strftime("%H:%M:%S")
    ready = cfg["schedule"].get("eod_ready_hms", "15:30:00")
    comp = [d for d in info["dates"] if d < today or (d == today and hms >= ready)]
    return (max(comp) if comp else None), info


def universe_asof(asof, cfg=None):
    """点时成分宇宙：cache/membership.json 中 ≤ asof 最近一期快照；缺失回退公开市值接口。"""
    cfg = cfg or C.load_config()
    m = C.read_json(os.path.join(C.BASE, "cache", "membership.json"), {}) or {}
    best = None
    for k in m:
        if k <= asof and (best is None or k > best):
            best = k
    if best:
        u = sorted({str(s).lower() for s in m[best]})
    else:
        u = []
    if not u:
        try:
            url = f"{cfg['data']['arena_data_url']}/universe?date={asof}&top=300"
            with urllib.request.urlopen(url, timeout=15) as r:
                j = json.loads(r.read().decode("utf-8"))
            rows = j.get("universe") or j.get("rows") or j.get("data") or []
            if isinstance(rows, list):
                for it in rows:
                    if isinstance(it, str):
                        u.append(it.lower())
                    elif isinstance(it, dict) and (it.get("symbol") or it.get("code")):
                        s = str(it.get("symbol") or it.get("code"))
                        try:
                            u.append(split_symbol(s)[0] + split_symbol(s)[1])
                        except Exception:
                            pass
            u = sorted(set(u))
        except Exception:
            pass
    return u


def all_universe_symbols(asof, cfg=None):
    cfg = cfg or C.load_config()
    u = universe_asof(asof, cfg)
    idx = cfg["universe"]["index_symbol"]
    return sorted(set(u) | {idx} | set(cfg["universe"].get("extra_universe_symbols") or []))


def _load_val_cache():
    """Per-symbol cache with cheap mtime/size invalidation.

    The 16:05 refresher and external research tools replace files atomically;
    unchanged symbols stay in memory while changed symbols are re-read.
    """
    paths = glob.glob(os.path.join(C.BASE, "cache", "val", "*.json"))
    live = set()
    for vp in paths:
        sym = os.path.basename(vp)[:-5].lower()
        live.add(sym)
        try:
            st = os.stat(vp)
            sig = (st.st_mtime_ns, st.st_size)
            if sym in _VAL_CACHE and _VAL_STAT.get(sym) == sig:
                continue
            d = json.load(open(vp, encoding="utf-8"))
            rows = d.get("rows") or (d if isinstance(d, list) else []) or []
            rows = [r for r in rows if (r.get("date") or "")[:10]]
            rows.sort(key=lambda r: (r.get("date") or "")[:10])
            ds = [(r.get("date") or "")[:10] for r in rows]
            pes = [r.get("pe_ttm") for r in rows]
            mcs = [r.get("total_market_cap") for r in rows]
            _VAL_CACHE[sym] = (ds, pes, mcs)
            _VAL_STAT[sym] = sig
        except Exception:
            continue
    for sym in set(_VAL_CACHE) - live:
        _VAL_CACHE.pop(sym, None)
        _VAL_STAT.pop(sym, None)
    return _VAL_CACHE

def valuation_at(asof):
    out = {}
    vc = _load_val_cache()
    for sym, (ds, pes, mcs) in vc.items():
        k = bisect.bisect_left(ds, asof) - 1   # 严格 < asof，与 factor-lab 一致
        if k >= 0:
            pe = pes[k]
            out[sym] = {"pe_ttm": (float(pe) if pe is not None and float(pe) > 0 else None),
                        "mcap": mcs[k]}
    return out


def _consol_path(sym):
    return os.path.join(C.BASE, "cache", "actions_consol", f"{sym.lower()}.json")


def _merge_act_dicts(dst, src):
    """合并事件 dict（validated=True 覆盖非 validated；忽略 _ 开头的元数据键）。"""
    for k, v in (src or {}).items():
        if k.startswith("_") or not isinstance(v, dict) or len(k) < 10:
            continue
        d10 = k[:10]
        if not v.get("date"):
            v = dict(v, date=d10)
        if v.get("validated") or d10 not in dst or not dst[d10].get("validated"):
            if v.get("validated") or d10 not in dst:
                dst[d10] = v


def _consolidate_from_loose(sym):
    """首次迁移：把历史散表合并成每股一张表并落盘（此后永不再扫散表）。"""
    dst = {}
    cdir = os.path.join(C.BASE, "cache", "actions")
    files = glob.glob(os.path.join(cdir, f"{sym.lower()}-*.json"))
    for validated_pass in (False, True):
        for sp in files:
            try:
                d = json.load(open(sp, encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(d, dict):
                continue
            for k, v in d.items():
                if k.startswith("_") or not isinstance(v, dict) or len(k) < 10:
                    continue
                if bool(v.get("validated")) == validated_pass:
                    _merge_act_dicts(dst, {k[:10]: v})
    os.makedirs(os.path.dirname(_consol_path(sym)), exist_ok=True)
    C.atomic_write_json(_consol_path(sym), {"symbol": sym.lower(), "acts": dst})
    return dst


def get_actions_map(symbols, start, end, raw_map, cfg=None, allow_net=True, refresh_daily=True):
    """每股一张合并事件表（cache/actions_consol/<sym>.json）+ 每自然日每标的最多一次官方增量刷新。"""
    ca = C.get_ca()
    cfg = cfg or C.load_config()
    state_p = os.path.join(C.BASE, "state", "actions_refreshed.json")
    refreshed = C.read_json(state_p, {}) or {}
    today_key = C.today_bj()
    need_fetch = []
    consol = {}
    for sym in symbols:
        s = sym.lower()
        d = C.read_json(_consol_path(s), None)
        if d is None or not isinstance(d.get("acts"), dict):
            acts = _consolidate_from_loose(s)
        else:
            acts = d["acts"]
        consol[s] = acts
        if allow_net and refresh_daily and refreshed.get(s) != today_key:
            need_fetch.append(s)

    if need_fetch:
        vstart = "2015-06-01"
        def _fetch(s):
            bars = sorted(raw_map.get(s, {}).values(), key=lambda b: b["ts"])
            bars = [b for b in bars if b["ts"] <= end]
            try:
                fresh = ca.load_actions(s, start, end, bars=bars, refresh=False, ttl=86400, vstart=vstart)
                return s, fresh
            except Exception:
                return s, {}
        with ThreadPoolExecutor(max_workers=16) as ex:
            for s, fresh in ex.map(_fetch, need_fetch):
                merged = dict(consol.get(s) or {})
                _merge_act_dicts(merged, fresh or {})
                # 截断到 [start, end] 保证点时口径（窗外日期本就不进窗口 bars）
                merged = {k: v for k, v in merged.items() if start <= k <= end}
                C.atomic_write_json(_consol_path(s), {"symbol": s, "acts": merged})
                consol[s] = merged
                refreshed[s] = today_key
        C.atomic_write_json(state_p, refreshed)

    out = {s.lower(): {k: v for k, v in (consol.get(s.lower()) or {}).items() if start <= k <= end}
           for s in symbols}
    return out


def build_ctx(asof, universe=None, lookback=None, extra_future=0, cfg=None, allow_net=True,
              horizon_days=5, need_dates=None):
    """构造标准 ctx；need_dates（可选升序交易日列表）用于调用方指定窗口精确切片。"""
    cfg = cfg or C.load_config()
    u = list(universe) if universe is not None else universe_asof(asof, cfg)
    idx = cfg["universe"]["index_symbol"]
    lookback = int(lookback or cfg["universe"]["lookback_bars"])
    hstart = cfg["data"]["history_start"]
    all_syms = sorted(set(u) | {idx} | set(cfg["universe"].get("extra_universe_symbols") or []))
    raw_map = ensure_bars(all_syms, hstart, asof if extra_future == 0 else _future_end(asof, extra_future, cfg),
                          cfg=cfg, allow_net=allow_net)
    acts = get_actions_map(all_syms, hstart, asof, raw_map, cfg=cfg, allow_net=allow_net)
    trade_dates = sorted(k for k in raw_map.get(idx, {}) if k <= asof)
    if not trade_dates:
        # 指数缓存异常时用成分股日期并集兜底
        trade_dates = sorted({k for s in u for k in raw_map.get(s, {}) if k <= asof})
    if need_dates is None:
        lo_dates = trade_dates[-lookback:] if lookback > 0 else trade_dates
    else:
        lo_dates = [d for d in need_dates if d <= asof][-lookback:]
        lo_dates = lo_dates or trade_dates[-lookback:]
    lo = lo_dates[0] if lo_dates else hstart
    fut_dates = []
    if extra_future > 0:
        all_td = sorted(raw_map.get(idx, {}).keys())
        later = [d for d in all_td if d > asof][:extra_future]
        fut_dates = later

    bars_out = {}
    keep_set = set(lo_dates) | set(fut_dates)
    acts_clean = {s: {k: v for k, v in (acts.get(s) or {}).items() if not k.startswith("_")}
                  for s in all_syms}
    for s in all_syms:
        sm = raw_map.get(s, {})
        rlist = [sm[k] for k in sorted(sm.keys()) if k in keep_set]
        if not rlist:
            continue
        a = acts_clean.get(s) or {}
        adj = ca_adj(rlist, a)
        if extra_future == 0:
            adj = [b for b in adj if b["ts"] <= asof]
            adj = adj[-lookback:] if lookback > 0 else adj
        bars_out[s] = adj
        # 引擎用未复权+公司行动（仅 build_ctx 顺带提供接口给需要者；批量引擎数据用 build_engine_panel）
    ctx = {
        "asof": asof,
        "universe": u,
        "bars": bars_out,
        "valuation": valuation_at(asof),
        "fundamentals": load_fund_pit(asof),
        "fund_dir": os.path.join(C.BASE, "cache", "fund"),
        "val_dir": os.path.join(C.BASE, "cache", "val"),
        "forecast_dir": os.path.join(C.BASE, "cache", "forecast"),
        # 宿主机共享盘根（信号 worker 在宿主机跑；容器路径 /data/share 不存在）。
        # 仅作只读数据定位提示，信号仍应自行兼容两处路径。
        "share_dir": os.path.dirname(C.BASE.rstrip("/")),
        "arena_data_url": cfg["data"]["arena_data_url"],
        "horizon_days": horizon_days,
        "params": {},
    }
    return ctx


_FUND_CACHE = {"key": None, "val": {}}


def load_fund_pit(asof):
    """点时季度财报（NOTICE_DATE < asof，按报告期升序每股最多 12 期），按天缓存内存结果。"""
    import fund_refresh as FR
    key = (asof, int(os.path.getmtime(FR.REFRESH_STATE)) if os.path.exists(FR.REFRESH_STATE) else 0)
    if _FUND_CACHE["key"] == key:
        return _FUND_CACHE["val"]
    val = FR.load_fundamentals_pit(asof)
    _FUND_CACHE["key"] = key
    _FUND_CACHE["val"] = val
    return val


def _future_end(asof, extra_future, cfg):
    # 多取约 3 倍自然日保证覆盖 extra_future 个交易日
    dt = datetime.strptime(asof, "%Y-%m-%d") + timedelta(days=max(30, extra_future * 4))
    today = C.today_bj()
    e = dt.strftime("%Y-%m-%d")
    return min(e, today)


def ca_adj(rlist, acts):
    ca = C.get_ca()
    return ca.adjusted_view(rlist, acts)


def ca_attach(rlist, acts):
    ca = C.get_ca()
    return ca.attach_actions(rlist, acts)


def build_panels(symbols_with_index, start, end, cfg=None, allow_net=True, refresh_actions=True):
    """为引擎回测/逐日推进准备：eng_by_date[date][sym]=原始挂行动 bar, adj_dates, ctx bars 窗口切片缓存。

    返回 dict: {
      dates: [...],            # 指数交易日（start..end）
      eng_by_date: {d: {sym: bar_raw_with_action}},
      raw_by_sym: {sym: {date: bar}},
      acts: {sym: acts},
    }
    """
    cfg = cfg or C.load_config()
    syms = sorted(set(symbols_with_index))
    raw_map = ensure_bars(syms, cfg["data"]["history_start"], end, cfg=cfg, allow_net=allow_net)
    acts = get_actions_map(syms, cfg["data"]["history_start"], end, raw_map, cfg=cfg,
                           allow_net=allow_net, refresh_daily=refresh_actions)
    idx = cfg["universe"]["index_symbol"]
    all_dates_set = set(raw_map.get(idx, {}).keys())
    if not all_dates_set:
        all_dates_set = {k for s in syms for k in raw_map.get(s, {})}
    dates = sorted(d for d in all_dates_set if start <= d <= end)
    eng_by_date = {d: {} for d in dates}
    for s in syms:
        rl = [raw_map.get(s, {})[k] for k in sorted(raw_map.get(s, {})) if start <= k <= end]
        for b in ca_attach(rl, acts.get(s) or {}):
            if b["ts"] in eng_by_date:
                eng_by_date[b["ts"]][s] = b
    return {"dates": dates, "eng_by_date": eng_by_date, "raw_by_sym": raw_map, "acts": acts}


def open_bar(s, d, b, vol_share=0.15):
    return {"symbol": s, "ts": f"{d}T09:30:00", "open": b["open"], "high": b["open"],
            "low": b["open"], "close": b["open"], "volume": (b.get("volume") or 0) * vol_share,
            "prev_close": b.get("prev_close"),
            **({"action": b["action"]} if b.get("action") else {})}


def close_bar(s, d, b):
    return {"symbol": s, "ts": f"{d}T15:00:00", "open": b["open"], "high": b["high"],
            "low": b["low"], "close": b["close"], "volume": b.get("volume") or 0,
            "prev_close": b.get("prev_close"),
            **({"action": b["action"]} if b.get("action") else {})}
