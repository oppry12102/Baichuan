#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stock-live 独立行情与 ctx 数据层。

原则：
- 自有按标的→{date: bar} 字典缓存（cache/bars/<sym>.json），原子写；绝不信任文件名日期。
- 三源统一缓存：当日 mkt 优先、历史 d093 优先、缺格新浪分钟聚合补；
  每根 bar 带 src 与 sources={price,volume}，三源分歧写 state/sources_health.json；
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
import re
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
_LAST_FETCH = {}          # sym -> {end, raw, summary}，仅供当轮三源对账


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


def _http_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "stock-live/three-sources"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _mkt_symbol(sym):
    market, code = split_symbol(sym)
    return f"{code}.{market.upper()}"


def _source_urls(sym, start, end, cfg=None, token=None):
    cfg = cfg or C.load_config()
    toks = C.load_tokens()
    mkt, code = split_symbol(sym)
    q = urllib.parse.urlencode({
        "market": mkt, "code": code, "freq": "1d", "start": start, "end": end,
        "limit": 10000, "token": toks.get("d093", ""),
    })
    q2 = urllib.parse.urlencode({
        "symbol": f"{code}.{mkt.upper()}", "start": start, "end": end,
        "limit": 10000, "token": toks.get("mkt", "") if token is None else token,
    })
    return (cfg["data"]["d093_url"] + "?" + q,
            cfg["data"]["mkt_url"] + "?" + q2)


def _with_src(bar, src):
    return dict(bar, src=src, sources={"price": src, "volume": src})


def _merge_source_maps(primary, secondary, primary_name, secondary_name, end):
    """日期并集；当日/尾部 primary 优先，更早历史 secondary 优先。"""
    merged = {}
    for day in sorted(set(primary) | set(secondary)):
        if day in primary and (day == end or day not in secondary):
            merged[day] = _with_src(primary[day], primary_name)
        elif day in secondary:
            merged[day] = _with_src(secondary[day], secondary_name)
        else:
            merged[day] = _with_src(primary[day], primary_name)
    return merged


def fetch_remote_pair(sym, start, end, cfg=None, timeout=20, include_d093=True):
    """并行抓两日线源；当日 mkt、历史 d093，缺口留给新浪补。

    include_d093=False 是 mkt 就绪快路：不让慢源网络等待阻塞今日结算；
    调用方应随后用后台 refresh_source_audit 完成三源对账。
    """
    cfg = cfg or C.load_config()
    u1, u2 = _source_urls(sym, start, end, cfg)
    jobs = [("mkt", u2)] + ([("d093", u1)] if include_d093 else [])
    raw = {"d093": {}, "mkt": {}}
    errors = {}
    def _one(src, url):
        try:
            j = _http_json(url, timeout)
            rows = j.get("data") if src == "d093" else j.get("rows")
            return src, _norm_rows(rows or [], start, end), None
        except Exception as exc:
            return src, {}, f"{type(exc).__name__}: {exc}"[:180]
    with ThreadPoolExecutor(max_workers=len(jobs)) as ex:
        for src, bars, err in ex.map(lambda a: _one(*a), jobs):
            raw[src] = bars
            if err:
                errors[src] = err
    merged = _merge_source_maps(raw["mkt"], raw["d093"], "mkt", "d093", end)
    used = sorted({b["src"] for b in merged.values()})
    summary = {"selected": "+".join(used) if used else "none", "errors": errors,
               "dates": {k: sorted(v) for k, v in raw.items()}}
    return merged, summary, raw

def fetch_remote_legacy(sym, start, end, cfg=None, timeout=20):
    """旧双源实现：仅供离线回归与特殊历史诊断，不是生产更新路径。"""
    cfg = cfg or C.load_config()
    u1, u2 = _source_urls(sym, start, end, cfg)
    primary = {}
    for attempt in (1, 2):
        try:
            primary = _norm_rows(_http_json(u1, timeout).get("data") or [], start, end)
            if primary:
                break
        except Exception:
            time.sleep(0.4 * attempt)
    if primary and max(primary) >= end:
        return primary, "d093"
    try:
        secondary = _norm_rows(_http_json(u2, timeout).get("rows") or [], start, end)
    except Exception:
        secondary = {}
    if secondary:
        merged = dict(secondary)
        merged.update(primary)
        return merged, ("d093+mkt" if primary else "mkt")
    return (primary, "d093") if primary else ({}, "none")


def fetch_remote(sym, start, end, cfg=None, timeout=20):
    """统一三源缓存的远端入口；分歧由 refresh_source_audit 留痕。"""
    bars, summary, _ = fetch_remote_pair(sym, start, end, cfg=cfg, timeout=timeout)
    return bars, summary["selected"]


def fetch_daily_source(sym, start, end, source, cfg=None, timeout=12):
    """抓单一来源，保留 last_update_at/eod_batch_at 等来源元数据。"""
    cfg = cfg or C.load_config()
    u1, u2 = _source_urls(sym, start, end, cfg)
    url = u1 if source == "d093" else u2
    j = _http_json(url, timeout)
    rows = j.get("data") if source == "d093" else j.get("rows")
    return _norm_rows(rows or [], start, end), {
        "last_update_at": j.get("last_update_at"), "n": j.get("n"),
        "fetched_at": C.now_bj().isoformat(),
    }


def mkt_ready_probe(cfg=None, timeout=3):
    """mkt v0.29 /ready 轻量正门；绝不把 stats 非陈旧等同于 universe 覆盖。"""
    cfg = cfg or C.load_config()
    base = cfg["data"]["mkt_url"].rsplit("/kline/daily", 1)[0]
    q = urllib.parse.urlencode({"token": C.load_tokens().get("mkt", "")})
    try:
        j = _http_json(base + "/ready?" + q, timeout)
        return dict(j, ok=bool(j.get("ready") and not j.get("stale")), error=None)
    except Exception as exc:
        return {"ready": False, "ok": False, "error": f"{type(exc).__name__}: {exc}"[:180]}


def sina_daily_from_minutes(sym, date):
    """由新浪当日分钟缓存构造日线；必须有 15:00 末根才视为 EOD 参考。

    聚合结果始终携带确认/校正元数据。没有 close_confirmed_at 的 15:00
    末根只能标记为未确认参考，绝不能冒充已收敛的官方收盘。
    """
    path = os.path.join(C.BASE, "cache", "minute", date, f"{sym.lower()}.json")
    doc = C.read_json(path, {}) or {}
    rows = [r for r in (doc.get("bars") or []) if str(r.get("ts", "")).startswith(date)]
    rows.sort(key=lambda r: str(r.get("ts", "")))
    if not rows or str(rows[-1].get("ts", ""))[11:19] != "15:00:00":
        return None
    try:
        out = _norm_rows(rows, date, date).get(date)
        if not out:
            return None
        correction = doc.get("close_correction") or {}
        official_volume = correction.get("official_volume")
        out.update({
            "open": float(rows[0]["open"]), "close": float(rows[-1]["close"]),
            "high": max(float(r["high"]) for r in rows),
            "low": min(float(r["low"]) for r in rows),
            "volume": (float(official_volume) if official_volume is not None
                         else sum(float(r.get("volume") or 0) for r in rows)),
            "minute_bars": len(rows), "minute_last_ts": rows[-1]["ts"],
            "close_confirmed_at": doc.get("close_confirmed_at"),
            "close_source": doc.get("close_source") or doc.get("source") or "sina",
            "close_correction": correction or None,
            "aggregate_quality": ("close_confirmed" if doc.get("close_confirmed_at")
                                  else "unconfirmed_15:00"),
        })
        return _with_src(out, "sina")
    except (TypeError, ValueError, KeyError):
        return None


def _readiness_cfg(cfg):
    return (cfg or C.load_config()).get("data", {}).get("readiness", {}) or {}


def _diff(a, b):
    a, b = float(a or 0), float(b or 0)
    return abs(a - b), (abs(a - b) / abs(b) if b else (0.0 if a == 0 else None))


def reconcile_three_sources(date, symbols, observations, cfg=None):
    """纯函数三源对账。observations[sym][src][date] = 未复权日线。

    价格与成交量分歧都逐项留痕；只有 primary_source 对新浪超阈会阻塞该源，
    其它源间分歧照样可见，不会在选择高优先级源时被静默吞掉。
    """
    rc = _readiness_cfg(cfg)
    price_rel = float(rc.get("price_rel_tolerance", 0.005))
    price_floor = float(rc.get("price_abs_floor", 0.02))
    volume_rel = float(rc.get("volume_rel_tolerance", 0.10))
    symbols = sorted(set(symbols))
    n = len(symbols)
    coverage = {src: 0 for src in ("mkt", "d093", "sina")}
    missing = {src: [] for src in coverage}
    divergences = []
    source_stats = {src: {"compared": 0, "failed": 0, "max_price_rel_diff": 0.0,
                          "max_volume_rel_diff": 0.0} for src in ("mkt", "d093")}
    pair_counts = {}
    for sym in symbols:
        obs = observations.get(sym) or {}
        bars = {src: ((obs.get(src) or {}).get(date)) for src in coverage}
        for src, bar in bars.items():
            if bar:
                coverage[src] += 1
            else:
                missing[src].append(sym)
        for left, right in (("mkt", "sina"), ("d093", "sina"), ("mkt", "d093")):
            a, b = bars.get(left), bars.get(right)
            if not a or not b:
                continue
            pair = f"{left}:{right}"
            pair_counts[pair] = pair_counts.get(pair, 0) + 1
            failed_fields = []
            for field in ("close", "volume"):
                av, bv = a.get(field), b.get(field)
                if av is None or bv is None:
                    continue
                absolute, relative = _diff(av, bv)
                threshold = ((max(price_floor, price_rel * abs(float(bv)))
                              if field == "close" else volume_rel * abs(float(bv))))
                # 低价股允许 2 分钱；量判据用相对差，零成交量只在两者都零时通过。
                failed = (relative is None or absolute > threshold + 1e-12)
                if right == "sina" and left in source_stats:
                    stat = source_stats[left]
                    if field == "close" and relative is not None:
                        stat["max_price_rel_diff"] = max(stat["max_price_rel_diff"], relative)
                    if field == "volume" and relative is not None:
                        stat["max_volume_rel_diff"] = max(stat["max_volume_rel_diff"], relative)
                    if failed:
                        failed_fields.append(field)
                if failed:
                    divergences.append({
                        "symbol": sym, "pair": pair, "field": field,
                        left: av, right: bv, "abs_diff": absolute, "rel_diff": relative,
                        "abs_tolerance": threshold,
                    })
            if right == "sina" and left in source_stats:
                source_stats[left]["compared"] += 1
                if failed_fields:
                    source_stats[left]["failed"] += 1
    max_div_ratio = float(rc.get("divergence_ratio_max", 0.02))
    ref_min = float(rc.get("sina_reference_min", 0.90))
    ref_coverage = coverage["sina"] / n if n else 0.0
    for src, stat in source_stats.items():
        compared = stat["compared"]
        stat["coverage"] = coverage[src] / n if n else 0.0
        stat["pass_ratio"] = ((compared - stat["failed"]) / compared) if compared else 0.0
        stat["ok"] = bool(compared and ref_coverage >= ref_min
                          and stat["failed"] / compared < max_div_ratio)
    return {
        "date": date, "symbols": n, "reference": "sina_15:00",
        "reference_coverage": ref_coverage, "reference_min": ref_min,
        "coverage": {k: (v / n if n else 0.0) for k, v in coverage.items()},
        "covered": coverage, "missing": missing, "pair_compared": pair_counts,
        "source_reconciliation": source_stats,
        "thresholds": {"price_rel": price_rel, "price_abs_floor": price_floor,
                       "volume_rel": volume_rel, "divergence_ratio_max": max_div_ratio},
        "divergence_count": len(divergences), "divergences": divergences,
    }


def _health_path(date=None):
    if date:
        return os.path.join(C.BASE, "state", "sources_health", f"{date}.json")
    return os.path.join(C.BASE, "state", "sources_health.json")


_HEALTH_LOCK = threading.RLock()


def write_sources_health(report):
    report = dict(report, updated_at=C.now_bj().isoformat())
    with _HEALTH_LOCK:
        # 每日档案永远保留；latest 只能向前推进，旧日后台审计不得盖掉新日。
        if report.get("date"):
            C.atomic_write_json(_health_path(report["date"]), report)
        latest = C.read_json(_health_path(), {}) or {}
        if not latest.get("date") or str(report.get("date") or "") >= str(latest.get("date")):
            C.atomic_write_json(_health_path(), report)
    return report


def _selected_sources(merged):
    return {s: {d: b.get("src") for d, b in bars.items()} for s, bars in merged.items()}


def _base_health(asof, symbols, observations, cfg, probe=None):
    recon = reconcile_three_sources(asof, symbols, observations, cfg)
    min_cov = float(_readiness_cfg(cfg).get("coverage_min", 0.98))
    now_iso = C.now_bj().isoformat()
    out = {}
    for src in ("mkt", "d093", "sina"):
        stat = recon["source_reconciliation"].get(src)
        out[src] = {
            "source": src, "date": asof if recon["covered"][src] else None,
            "eod_batch_at": ((probe or {}).get("daily_eod_batch_at") if src == "mkt" else None),
            "coverage": recon["coverage"][src], "covered": recon["covered"][src],
            "universe": len(symbols),
            "ok": (recon["coverage"][src] >= min_cov if src == "sina"
                   else bool(stat and stat["ok"] and recon["coverage"][src] >= min_cov)),
            "last_check": now_iso, "reconciliation": stat,
            "missing": recon["missing"][src],
        }
    return recon, out


def _migrate_legacy_sources(sym, bars, end, cfg):
    """旧缓存无 src：当日 amount 非空按 mkt，旧日默认 d093；显式 sina 保留。"""
    flog = _fetch_log().get(sym, {})
    if str(flog.get("src") or "") == "sina":
        default = "sina"
    else:
        default = None
    changed = False
    for day, bar in bars.items():
        if bar.get("src") in ("mkt", "d093", "sina"):
            bar["sources"] = {"price": bar["src"], "volume": bar["src"]}
            continue
        src = default or ("mkt" if day == end else "d093")
        bar.update(_with_src(bar, src))
        changed = True
    if changed:
        save_local_bars(sym, bars)
    return bars


def assess_ready_source(source, asof, cfg=None, probe=None):
    """候选源全量核验：mkt 快路 + d093 独立路，均以新浪为参考。

    mkt 探针批次未变时可复用同源缓存；批次变化或首次检查必须全量重抓，
    防止「/ready 新鲜、universe 却是旧尾」假阳性。d093 不拿缓存虚增覆盖。
    """
    cfg = cfg or C.load_config()
    symbols = all_universe_symbols(asof, cfg)
    start = (datetime.strptime(asof, "%Y-%m-%d") - timedelta(days=12)).strftime("%Y-%m-%d")
    syms = sorted(set(symbols) | {cfg["universe"]["index_symbol"]})
    old = C.read_json(_health_path(), {}) or {}
    same_batch = bool(source == "mkt" and probe and old.get("ready_asof") == asof
                      and (old.get("mkt_probe") or {}).get("daily_eod_batch_at")
                      == probe.get("daily_eod_batch_at"))
    raw_by_sym, merged, todo = {}, {}, []
    for sym in syms:
        local = dict(load_local_bars(sym))
        local = _migrate_legacy_sources(sym, local, asof, cfg)
        merged[sym] = local
        if source == "d093" or not same_batch or asof not in local:
            todo.append(sym)
    def _one(sym):
        return sym, fetch_remote_pair(sym, start, asof, cfg,
                                      timeout=float(cfg["data"].get("fetch_timeout_s", 6)),
                                      include_d093=(source == "d093"))
    if todo:
        with ThreadPoolExecutor(max_workers=int(cfg["data"].get("fetch_workers", 24))) as ex:
            for sym, (bars, summary, raw) in ex.map(_one, todo):
                raw_by_sym[sym] = raw
                merged[sym].update(bars)
                _LAST_FETCH[sym] = {"end": asof, "raw": raw, "summary": summary}
        for sym in todo:
            if merged[sym] != load_local_bars(sym):
                save_local_bars(sym, merged[sym])
    observations = {}
    for sym in symbols:
        raw = raw_by_sym.get(sym) or {}
        local_today = merged.get(sym, {}).get(asof)
        # 同批次复用只认 mkt 显式来源；不同批次已全量重抓，旧缓存不得顶缺。
        mkt_today = ({asof: local_today} if same_batch and local_today
                     and local_today.get("src") == "mkt" else raw.get("mkt") or {})
        d093_today = raw.get("d093") or {}
        sina = sina_daily_from_minutes(sym, asof)
        observations[sym] = {"mkt": mkt_today, "d093": d093_today,
                             "sina": {asof: sina} if sina else {}}
    recon, src_health = _base_health(asof, symbols, observations, cfg, probe)
    min_cov = float(_readiness_cfg(cfg).get("coverage_min", 0.98))
    idx = cfg["universe"]["index_symbol"]
    cov = recon["coverage"].get(source, 0.0)
    stat = recon["source_reconciliation"].get(source, {})
    idx_ok = asof in ((observations.get(idx) or {}).get(source) or {})
    ready = bool(cov >= min_cov and idx_ok and stat.get("ok"))
    reasons = []
    if cov < min_cov:
        reasons.append(f"{source}_coverage={cov:.4f}<{min_cov:.4f}")
    if not idx_ok:
        reasons.append(f"{source}_missing_index={idx}")
    if not stat.get("ok"):
        reasons.append(f"{source}_sina_reconciliation_failed")
    report = {"version": 1, "date": asof, "ready": ready,
              "ready_source": source if ready else None, "ready_asof": asof if ready else None,
              "ready_reasons": reasons, "sources": src_health, "reconciliation": recon,
              "mkt_probe": {k: v for k, v in (probe or {}).items() if k != "token"},
              "selected_sources": _selected_sources(merged),
              "cache_guard": old.get("cache_guard") or {},
              "cache_rule": "date_union;today_mkt;history_d093;missing_sina",
              "audit_pending": [] if source == "d093" else ["d093"],
              "note": "候选源全量覆盖+新浪对账；d093 后台补审。历史账本/成交/净值不因晚到对账重写。"}
    write_sources_health(report)
    info = {"dates": sorted(merged.get(idx) or {}), "bars": merged.get(idx) or {},
            "source": source if ready else "not_ready", "readiness": report}
    return ready, info

def refresh_source_audit(asof, cfg=None):
    """结算后的完整三源审计：独立并行抓 mkt/d093，不改已结算账本。"""
    cfg = cfg or C.load_config()
    symbols = all_universe_symbols(asof, cfg)
    start = (datetime.strptime(asof, "%Y-%m-%d") - timedelta(days=12)).strftime("%Y-%m-%d")
    observations = {}
    summaries = {}
    def _one(sym):
        try:
            bars, summary, raw = fetch_remote_pair(
                sym, start, asof, cfg, timeout=float(cfg["data"].get("fetch_timeout_s", 6)))
            return sym, raw, summary
        except Exception as exc:
            return sym, {"mkt": {}, "d093": {}}, {"error": str(exc)[:180]}
    with ThreadPoolExecutor(max_workers=int(cfg["data"].get("fetch_workers", 24))) as ex:
        for sym, raw, summary in ex.map(_one, symbols):
            sina = sina_daily_from_minutes(sym, asof)
            raw["sina"] = {asof: sina} if sina else {}
            observations[sym] = raw
            summaries[sym] = summary
    recon, src_health = _base_health(asof, symbols, observations, cfg)
    source_errors = {src: sorted({(summaries.get(s) or {}).get("errors", {}).get(src)
                                 for s in symbols
                                 if (summaries.get(s) or {}).get("errors", {}).get(src)})
                     for src in ("mkt", "d093")}
    for src, errors in source_errors.items():
        src_health[src]["errors"] = errors[:8]
        src_health[src]["error_symbols"] = sum(1 for s in symbols
                                               if (summaries.get(s) or {}).get("errors", {}).get(src))
    old = C.read_json(_health_path(), {}) or {}
    # 保留实际放行凭据，后台审计失败不会 retroactively 改写成未就绪。
    ready = old.get("ready_asof") == asof
    report = {"version": 1, "date": asof, "ready": ready,
              "ready_source": old.get("ready_source") if ready else None,
              "ready_asof": asof if ready else None,
              "ready_reasons": old.get("ready_reasons") or [],
              "sources": src_health, "reconciliation": recon,
              "mkt_probe": old.get("mkt_probe") or {},
              "selected_sources": old.get("selected_sources") or {},
              "cache_guard": old.get("cache_guard") or {},
              "cache_rule": "date_union;today_mkt;history_d093;missing_sina",
              "audit_pending": [], "audit_completed_at": C.now_bj().isoformat(),
              "note": "三源分歧逐项记录；不静默覆盖、不回写历史账本。"}
    write_sources_health(report)
    return report

def _fetch_log():
    return C.read_json(os.path.join(C.BASE, "state", "bars_fetch_log.json"), {}) or {}


def _save_fetch_log(log):
    C.atomic_write_json(os.path.join(C.BASE, "state", "bars_fetch_log.json"), log)


_CACHE_EVENT_LOCK = threading.Lock()


def _merge_cache_bar(local, day, new_bar, at=None, tail_day=False):
    """合并一根日线并返回来源事件；日线官方值有权拒绝新浪降级覆盖。

    这是写入前的第二道防线。正常补缺入口还会先查 local，确保只有本地与
    mkt/d093 都缺失时才构造新浪聚合。官方源恢复后允许升级，并在 bar 与
    独立 journal 中同时留下旧值，不做无痕换值。
    """
    old = local.get(day)
    old_src = (old or {}).get("src")
    new_src = (new_bar or {}).get("src")
    at = at or C.now_bj().isoformat()
    base = {"day": day, "at": at, "from_src": old_src, "to_src": new_src}
    if old and old_src in ("mkt", "d093") and new_src == "sina":
        return dict(base, kind="blocked_downgrade",
                    reason="official_daily_bar_cannot_be_replaced_by_sina")
    value = dict(new_bar)
    # 同源后续刷新不能让既有升级凭据消失；只从条内保持，不在每次刷新重写 journal。
    if old and old.get("source_upgraded") and old_src == new_src:
        value["source_upgraded"] = old["source_upgraded"]
    upgraded = bool(old and old_src == "sina" and new_src in ("mkt", "d093"))
    if upgraded:
        value["source_upgraded"] = {
            "at": at, "from": old_src, "to": new_src,
            "reason": "official_daily_replaced_sina_minute_aggregate",
            "previous_close": old.get("close"), "previous_volume": old.get("volume"),
            "previous_close_correction": old.get("close_correction"),
        }
    def _same(a, b):
        if a is None and b is None:
            return True
        if a is None or b is None:
            return False
        try:
            a, b = float(a), float(b)
        except (TypeError, ValueError):
            return a == b
        return abs(a - b) <= max(1e-4, 1e-7 * max(abs(a), abs(b)))

    same_vals = bool(old is not None and not upgraded and old_src != new_src
                     and _same(old.get("close"), value.get("close"))
                     and _same(old.get("volume"), value.get("volume")))
    if same_vals and not (tail_day and old_src == "d093" and new_src == "mkt"):
        # a1de mail#2002 残差3：mkt↔d093 同值换源（close/volume 实质相同，常见于 mkt 单票
        # 瞬断时 d093 补上、下轮又切回）不是数据变化：保留原 bar 不动（src/amount 元数据
        # 不被顶掉，mkt 优先），不写 journal、不刷 cache_guard.last_events（原 12-10 共 300
        # 行逐只相同噪声），只在 fetch log 计 same_value_source_change 计数。
        # 唯一例外：就绪日被 d093 顶替后 mkt 恢复 —— 走下面的受控升级回 mkt（留旧值）。
        return dict(base, kind="same_value_source_change", same_value=True,
                    previous_close=old.get("close"), close=value.get("close"),
                    previous_volume=old.get("volume"), volume=value.get("volume"))
    if same_vals and tail_day and old_src == "d093" and new_src == "mkt":
        # 尾部（就绪日）mkt 恢复且数值相同：仍要落盘并留痕升级回 mkt（当日权威源要
        # 反映实际缓存；d093 不带 amount，被 d093 顶替会让 ctx.amount 缺项）。
        kind = "source_upgrade"
        value["source_upgraded"] = {
            "at": at, "from": old_src, "to": new_src,
            "reason": "tail_day_source_preferred_upgrade",
            "previous_close": old.get("close"), "previous_volume": old.get("volume"),
        }
        local[day] = value
        return dict(base, kind=kind, reason="tail_day_source_preferred_upgrade",
                    previous_close=old.get("close"), previous_volume=old.get("volume"),
                    close=value.get("close"), volume=value.get("volume"))
    local[day] = value
    kind = ("fill" if old is None else "source_upgrade" if upgraded
            else "source_change" if old_src != new_src else "refresh")
    event = dict(base, kind=kind)
    if kind == "source_change":
        event.update(same_value=False, previous_close=old.get("close"), close=value.get("close"),
                     previous_volume=old.get("volume"), volume=value.get("volume"))
    if upgraded:
        event.update(reason="official_daily_replaced_sina_minute_aggregate",
                     previous_close=old.get("close"), previous_volume=old.get("volume"),
                     close=value.get("close"), volume=value.get("volume"))
    return event


def _record_cache_events(events):
    """追加紧凑来源 journal，并把 latest health 的来源图同步到真实缓存。"""
    same_value = [dict(e) for e in events if e.get("kind") == "same_value_source_change"]
    rows = [dict(e) for e in events if e.get("kind") not in ("refresh", "same_value_source_change")]
    if not rows and not same_value:
        return
    path = os.path.join(C.BASE, "state", "bar_source_events.jsonl")
    if rows:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with _CACHE_EVENT_LOCK:
            with open(path, "a", encoding="utf-8") as f:
                for event in rows:
                    f.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
    with _HEALTH_LOCK:
        latest = C.read_json(_health_path(), {}) or {}
        health_date = str(latest.get("date") or "")
        selected = latest.get("selected_sources") or {}
        applied = []
        for event in rows:
            day, sym = str(event.get("day") or ""), event.get("symbol")
            if not sym or not day:
                continue
            # 未来函数检查可抓候选未来日，不得倒灌进最近就绪日的来源图；
            # 保护/拒绝事件仍进 journal，但不篡改原 selected_sources。
            if health_date and day > health_date:
                continue
            if event.get("kind") in ("fill", "source_upgrade", "source_change"):
                selected.setdefault(sym, {})[day] = event.get("to_src")
            applied.append(event)
        if not applied and not same_value:
            return
        latest["selected_sources"] = selected
        counts = {}
        for sources in selected.values():
            src = sources.get(health_date)
            if src:
                counts[src] = counts.get(src, 0) + 1
        guard = dict(latest.get("cache_guard") or {})
        guard.update({"last_sync_at": C.now_bj().isoformat(),
                      "last_batch_events": len(applied) + len(same_value),
                      "source_counts_on_health_date": counts,
                      "journal": "state/bar_source_events.jsonl",
                      "last_events": applied[-30:]})
        if same_value:
            guard["same_value_source_changes_total"] = int(
                guard.get("same_value_source_changes_total") or 0) + len(same_value)
            guard["last_same_value_source_change"] = {
                "at": C.now_bj().isoformat(), "count": len(same_value),
                "example": same_value[-1]}
        latest["cache_guard"] = guard
        write_sources_health(latest)


def _update_one_symbol(sym, need_start, end, cfg, force=False, allow_net=True, fetch_log=None,
                       changes_sink=None, allow_sina_fill=True):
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
            new_bars, summary, raw = fetch_remote_pair(
                sym, req_start, end, cfg, timeout=float(cfg["data"].get("fetch_timeout_s", 6)),
                include_d093=bool(cfg["data"].get("parallel_history_refresh", True)))
            src = summary["selected"]
            # 只有「本地无 + 两日线源本轮也无」才是真缺口。尤其不能因 mkt
            # 单票瞬断，用未收敛的新浪 15:00 聚合覆盖本地官方 mkt/d093。
            cache_events = []
            sina_fills = []
            now_iso = C.now_bj().isoformat()
            for day in sorted(set(raw.get("mkt", {})) | set(raw.get("d093", {})) | {end}):
                if not (req_start <= day <= end) or day in new_bars:
                    continue
                old = local.get(day)
                if old:
                    if old.get("src") in ("mkt", "d093"):
                        cache_events.append({
                            "day": day, "at": now_iso, "kind": "protected_official",
                            "from_src": old.get("src"), "to_src": old.get("src"),
                            "reason": "local_official_kept_daily_sources_missing",
                        })
                    continue
                if not allow_sina_fill:
                    # a1de mail#2417：15:05 收盘确认时不构造新浪兜底行（候选日只剩尾部 end，
                    # 读的仍是确认前的旧 15:00 分钟缓存，属自指来源）；官方日线没到就留空，
                    # 由后续 settle/ctx 的 ensure_bars（届时分钟缓存已带确认值）补。
                    continue
                sb = sina_daily_from_minutes(sym, day)
                if sb:
                    sb["cache_fill_reason"] = "local_mkt_d093_missing"
                    sb["fallback_reason"] = (
                        "sina_15:00_unconfirmed" if sb.get("aggregate_quality") != "close_confirmed"
                        else "sina_minute_aggregate_close_confirmed")
                    new_bars[day] = sb
                    sina_fills.append(day)
            _LAST_FETCH[sym] = {"end": end, "raw": raw, "summary": summary}
            # allow_sina_fill=False 且官方源本轮无当日行（15:05 常规情形）时什么都没写：
            # 不占 _FETCHED_TAIL、不写 flog（避免把「官方未到」的探测记成该日已完成取数，
            # 12 小时内挡住后续 ensure_bars 的补取）。
            if allow_sina_fill or new_bars or cache_events:
                _FETCHED_TAIL.add((sym, end))
            if new_bars:
                # tail_day（就绪日 mkt 优先受控升级）只对该标的**本地最新一天**成立；
                # 研究员回测传窄窗口（如 preview_backtest --end 2023-12-29）时，end 只是
                # 窗口终点并非尾部——旧写法 tail_day=(k == end) 会把历史日误当尾部，
                # 2027-01-01 因此产生 175 条无意义 source_upgrade 与 326 根历史 bar 换源。
                _local_max = max(local) if local else None
                for k, v in new_bars.items():
                    if req_start <= k <= end:
                        _tail = (k == end) and (_local_max is None or end >= _local_max)
                        event = _merge_cache_bar(local, k, v, at=now_iso, tail_day=_tail)
                        if event.get("kind") != "refresh":
                            cache_events.append(event)
                keys = sorted(local.keys())
                for i, k in enumerate(keys):
                    if i > 0:
                        local[k]["prev_close"] = local[keys[i - 1]]["close"]
                save_local_bars(sym, local)
            if allow_sina_fill or new_bars or cache_events:
                flog[sym] = {"end": end, "ts": time.time(), "src": src,
                             "errors": summary.get("errors") or {},
                             # 保留既有尾部 src；本批变更另在 cache_sources_delta 中可见。
                             "cache_sources": {k: local[k].get("src") for k in sorted(new_bars)
                                               if k in local},
                             "cache_sources_delta": {str(e.get("day")): {
                                 "from": e.get("from_src"), "to": e.get("to_src"),
                                 "kind": e.get("kind")} for e in cache_events},
                             "sina_fills": sina_fills,
                             "cache_changes": cache_events}
            if changes_sink is not None:
                changes_sink[sym] = cache_events
    _LAST_FETCH.setdefault(sym, {"end": end, "raw": {}, "summary": {"selected": "local"}})
    return sym, local


def ensure_bars(symbols, need_start, end, cfg=None, force=False, allow_net=True,
                allow_sina_fill=True):
    """取各标的日线缓存；allow_sina_fill=False 时只用 mkt/d093 官方源，不以新浪分钟聚合补行。"""
    cfg = cfg or C.load_config()
    syms = sorted({str(s).lower() for s in symbols if s})
    out = {}
    workers = int(cfg["data"].get("fetch_workers", 24))
    flog = _fetch_log()
    flog0 = dict(flog)                # a1de mail#3920 F6：本批开始时的快照（判定「我们改了什么」）
    changes_by_sym = {}

    def _wrap(s):
        # 每线程内修改共享 flog dict 键（各线程操作不同 symbol 键，GIL 下安全）
        return _update_one_symbol(s, need_start, end, cfg, force, allow_net, fetch_log=flog,
                                  changes_sink=changes_by_sym, allow_sina_fill=allow_sina_fill)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for s, loc in ex.map(_wrap, syms):
            out[s] = loc
    # 持久化取数记录（只更新本批 syms 对应键，避免覆盖其它并发写入）
    # a1de mail#3920 F6：旧代码无条件重写 state/bars_fetch_log.json——allow_net=False 什么都没
    # 改成也照样原子重写（回归测试因此触碰生产 state 的 mtime）。只为真变了的键落盘。
    disk_log = _fetch_log()
    changed = False
    for s in syms:
        if s in flog and flog.get(s) != flog0.get(s):
            disk_log[s] = flog[s]
            changed = True
    if changed:
        _save_fetch_log(disk_log)
    events = [dict(event, symbol=sym) for sym, changes in changes_by_sym.items()
              for event in changes]
    _record_cache_events(events)
    return out


def latest_index_info(cfg=None, quick_probe=None):
    """mkt/d093 并行读取指数近期日线，历史 d093、最新 mkt 优先。"""
    cfg = cfg or C.load_config()
    today = C.today_bj()
    start = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=40)).strftime("%Y-%m-%d")
    bars, summary, raw = fetch_remote_pair("sh000300", start, today, cfg, timeout=6, include_d093=False)
    if not bars:
        loc = load_local_bars("sh000300")
        keys = sorted(k for k in loc if k <= today)
        bars = {k: loc[k] for k in keys[-30:]}
        summary = {"selected": "local_cache", "errors": {}}
    return {"dates": sorted(bars), "bars": bars, "source": summary.get("selected"),
            "raw": raw, "source_errors": summary.get("errors") or {},
            "mkt_probe": quick_probe}


def _cached_asof_readiness(asof):
    doc = C.read_json(_health_path(), {}) or {}
    return doc if doc.get("ready") and doc.get("ready_asof") == asof else None


def complete_asof(cfg=None, now=None, readiness=True):
    """返回最近可结算交易日；候选 asof 必须过覆盖率与三源对账。"""
    cfg = cfg or C.load_config()
    now = now or C.now_bj()
    today = now.strftime("%Y-%m-%d")
    hms = now.strftime("%H:%M:%S")
    ready_hms = cfg["schedule"].get("eod_ready_hms", "15:30:00")
    rc = _readiness_cfg(cfg)
    today_window = hms >= ready_hms
    backoff = max(60, int(rc.get("retry_seconds", 300)))
    last = C.read_json(_health_path(), {}) or {}
    if today_window and last.get("date") == today and not last.get("ready"):
        try:
            last_check = datetime.fromisoformat(str(last.get("updated_at")))
            if (C.now_bj() - last_check).total_seconds() < backoff:
                info = latest_index_info(cfg)
                comp = [d for d in info["dates"] if d < today]
                return (max(comp) if comp else None), info
        except (TypeError, ValueError):
            pass
    probe = mkt_ready_probe(cfg) if readiness and today_window else None
    info = latest_index_info(cfg, quick_probe=probe)
    candidates = [d for d in info["dates"]
                  if d < today or (d == today and today_window)]
    if not candidates:
        return None, info
    latest = max(candidates)
    if readiness:
        cached = _cached_asof_readiness(latest)
        if cached:
            return latest, {"dates": info["dates"], "bars": info["bars"],
                            "source": cached.get("ready_source"), "readiness": cached}
        for source in ("mkt", "d093"):
            ok, full = assess_ready_source(source, latest, cfg, probe=probe)
            if ok:
                return latest, full
    return latest, info

_SYM_RE = re.compile(r"^(sh|sz|bj)\d{6}$")


def _valid_universe_symbols(v):
    """membership 一期快照的质量闸（a1de mail#3920 F3）：必须是 list、非空、每项都是规范符号。

    值不是 list（如字符串）→ 迭代会得到字符「符号」；混进坏项 → 部分宇宙。这里任一不满足
    就整期作废（返回 None，调用方走回退/空宇宙闸），绝不静默用残缺名单结算。
    """
    if not isinstance(v, list) or not v:
        return None
    out = set()
    for it in v:
        if isinstance(it, dict):
            it = it.get("symbol") or it.get("code") or it.get("SECUCODE") or ""
        sym = str(it).strip().lower().replace(".", "")
        if not _SYM_RE.match(sym):
            return None
        out.add(sym)
    return sorted(out)


def universe_asof(asof, cfg=None):
    """点时成分宇宙：cache/membership.json 中 ≤ asof 最近一期快照；缺失回退公开市值接口。

    a1de mail#3920 F3/F4 加固：
      - 主路径（membership.json）过质量闸 `_valid_universe_symbols`（类型/规范符号/非空）
        且行数 ≥ cfg.universe.membership_min_rows（默认 20；生产 108 期全 200 只）——
        旧代码只剩 1 期 3 只、或值是字符串，都会「非空 → 照常结算」。
      - 回退路径遇任何一行解析失败 → 整表作废（旧代码静默丢弃那行 = 部分宇宙）。
      - 响应带 stale（数据面取数失败回落旧缓存）→ 不认（旧代码只看 date 相符就接受）。
    """
    cfg = cfg or C.load_config()
    m = C.read_json(os.path.join(C.BASE, "cache", "membership.json"), {}) or {}
    min_rows = int((cfg.get("universe") or {}).get("membership_min_rows") or 20)
    best, u = None, []
    if isinstance(m, dict):
        for k in sorted(m):
            if k <= asof:
                best = k
    if best:
        cand = _valid_universe_symbols(m[best])
        if cand is not None and len(cand) >= min_rows:
            u = cand
        else:
            best = None
    if not u:
        # 回退：公开市值接口的按日快照。e62e mail#3602「200 + 完整数据 ≠ 数据属于请求的那一天」——
        # 这里不轻信请求成功：响应必须是 {ok, data:{date, rows}}、date 必须等于 asof，且每行 SECUCODE
        # 能解析，否则宁可回 []（由调用方 core.settle 的空宇宙闸拒绝结算），绝不拿别一天的名单当点时宇宙。
        # 旧实现的 `j.get("universe") or j.get("rows") or j.get("data")` 对真实响应（data 是 dict）
        # 永远取不到 list → 回退其实一直是空；现在按真实形状解析并补上日期校验。
        try:
            url = f"{cfg['data']['arena_data_url']}/universe?date={asof}&top=300"
            with urllib.request.urlopen(url, timeout=15) as r:
                j = json.loads(r.read().decode("utf-8"))
            if not isinstance(j, dict) or not j.get("ok") or j.get("stale"):
                raise RuntimeError("universe fallback not ok/stale")
            data = j.get("data") if isinstance(j, dict) else None
            if isinstance(data, dict):
                if str(data.get("date") or "")[:10] != asof:
                    raise RuntimeError(f"universe date mismatch: want {asof} got {data.get('date')}")
                rows = data.get("rows") or []
            else:
                rows = []                             # 其它形状（含无日期可验的旧形状）一律不认
            got, dropped = [], 0
            for it in rows:
                if isinstance(it, dict):
                    sc = str(it.get("SECUCODE") or it.get("symbol") or it.get("code") or "")
                elif isinstance(it, str):
                    sc = it
                else:
                    sc = ""
                try:
                    if not sc:
                        raise ValueError("no code")
                    if "." in sc:
                        code, mk = sc.split(".", 1)
                        got.append(mk.lower() + code)
                    else:
                        got.append(split_symbol(sc)[0] + split_symbol(sc)[1])
                except Exception:
                    dropped += 1
            # a1de mail#3920 F4-R1：有一行解析不了 → 整表作废（旧代码 continue 静默丢行 = 部分宇宙）
            if dropped:
                raise RuntimeError(f"universe fallback dropped {dropped} rows")
            u = sorted(set(got))
            if len(u) < min_rows:
                u = []
        except Exception:
            u = []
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
                # 持久合并表是**全量并集**，绝不按调用窗口截断（2027-01-01 生产事故：
                # 研究员跑 tools/preview_backtest.py --end 2023-12-29，这里把 consol 截到
                # [2017-01-01, 2023-12-29] 落盘 → 8 只票丢掉 2024/2025 共 20 条公司行动）。
                # 点时口径由下面的 out 切片保证（只把 [start,end] 返回给调用方），
                # 与落盘表无关。窗外的既有事件原样保留；fresh 只覆盖 [start,end]。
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
