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
# 自有缓存（val / forecast / fundamentals）上游修订事件账（追加写，2027-01-02 元尺 b823 mail#4856 问出
# 的缺口）。refresh_one 每次整份覆盖前先按自然键与旧文件对比：同一键内容变了记 revised、
# 旧有新无记 removed；**纯新增（新交易日）不算修订**。只记事件，不改任何刷新结果。
REVISION_LOG = os.path.join(C.BASE, "state", "cache_revision_events.jsonl")
RUNNING = threading.Lock()

# 取数窗口（2027-01-02，闻雷 4741 mail#5125 观测 → 平台复核后改）：
# 旧值 12 把 cache/forecast 截成「最新 12 行」，与 factor-lab / cc80 用的全量（≤50 行）不同源，
# 两个后果：① 任何人拿平台缓存回算历史都和 live 不等价（4741 实测 3f5d 1486/56100 对分数不同）；
# ② 极端情况下（某股在 2ea3 的 60 交易日 / 3f5d 的 40 交易日窗口内累计 ≥12 行）下一次新增行会
# **静默**把窗口内的行挤出去、改掉线上分数。data_plane 的 pageSize 上限就是 50
# （fetch_forecast / fetch_fundamentals 都是 min(limit, 50)），所以取 50 = 上游能给的全量。
# ctx 契约不变：load_fundamentals_pit 仍只取「点时可见的最近 12 期」（README 的 fundamentals 项）。
FORECAST_LIMIT = 50
FUNDAMENTALS_LIMIT = 50


_FORECAST_DATE_KEYS = ("NOTICE_DATE", "REPORT_DATE", "REPORTDATE", "date")


def _row_key(kind, row):
    """自然键（**只用来配对旧行/新行**；键以外的字段都是被比较字段，变了就记 revised）。

    - val：交易日 date。
    - forecast：(REPORT_DATE, PREDICT_FINANCE) —— 生产 510 文件 11833 行里 0 重复。旧口径用
      NOTICE_DATE，在 479/509 个文件里重复（同键最多 6 行），上游**纯重排**就会被记成 revised
      （观澜 a1de mail#4982 R1）。NOTICE_DATE 是点时过滤键（2ea3/3f5d 按 nd<asof 取行），放进
      被比较字段后它一变就是 revised，不会再隐身成 removed+新增。
    - fundamentals：REPORTDATE —— 生产 200 文件 0 重复。旧口径 (REPORTDATE|NOTICE_DATE) 把
      NOTICE_DATE 放在键里，上游一改 NOTICE_DATE（点时过滤 NOTICE_DATE < asof 正靠它）就变成
      removed/window_evicted + 纯新增，len=12 时只计数不进事件账 → 修订完全不可见
      （a1de mail#4982 R2）。改成键=REPORTDATE 后 NOTICE_DATE 变成被比较字段 → revised。
    已知边界：上游若改的是**键本身**（REPORTDATE / REPORT_DATE），仍表现为 removed+新增（满 limit
    时按窗口滑动只计数）——这层不猜，只在文档里写明。
    """
    if not isinstance(row, dict):
        return None
    if kind == "val":
        return str(row.get("date") or "")[:10] or None
    if kind == "forecast":
        rd = str(row.get("REPORT_DATE") or row.get("REPORTDATE") or "")[:10]
        pf = str(row.get("PREDICT_FINANCE") or "")
        if rd and pf:
            return f"{rd}|{pf}"
        for k in _FORECAST_DATE_KEYS:
            v = str(row.get(k) or "")[:10]
            if v:
                return v
        return None
    rd = str(row.get("REPORTDATE") or "")[:10]
    if rd:
        return rd
    return str(row.get("NOTICE_DATE") or "")[:10] or None


def _canon(rows):
    return json.dumps(rows, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _index(kind, rows):
    out = {}
    if not isinstance(rows, list):
        return out
    for r in rows:
        k = _row_key(kind, r)
        if k:
            out.setdefault(k, []).append(r)
    return out


def _canon_set(rows):
    """同键多行按内容排序（**行序无关**）：上游纯重排不算修订（a1de mail#4982 R1）。"""
    return sorted(_canon(r) for r in rows)


def _changed_fields(old_rows, new_rows):
    if len(old_rows) == 1 and len(new_rows) == 1 and isinstance(old_rows[0], dict) \
            and isinstance(new_rows[0], dict):
        a, b = old_rows[0], new_rows[0]
        return {f: [a.get(f), b.get(f)] for f in sorted(set(a) | set(b)) if a.get(f) != b.get(f)}
    return {"_rows": [_canon(old_rows)[:200], _canon(new_rows)[:200]]}


def diff_rows(kind, old_rows, new_rows, window_start=None, fetch_limit=None):
    """同一自然键上内容变化 / 旧有新无 → 事件列表；纯新增不算。

    两种「旧有新无」是**拉取窗口滑动**而不是上游删数据，标 change="window_evicted"
    （调用方不写进事件账、只计数），否则每轮都会产出假修订噪音：
      · window_start：val 的窗口起点是「今天−800 天」，键 < 起点的行是自然淘汰；
      · fetch_limit：forecast / fundamentals 都是 `/xxx?limit=N`（N=FORECAST_LIMIT /
        FUNDAMENTALS_LIMIT，现为 50 = data_plane 上限）取最新 N 条，新报告进来会把最老的一条
        挤出窗口 → 只要新列表长度 ≥ fetch_limit，
        「旧有新无」一律按窗口滑动算；只有新列表短于 limit 时的缺失才是真 removed。
    """
    ev = []
    o, n = _index(kind, old_rows), _index(kind, new_rows)
    for k in sorted(set(o) & set(n)):
        if _canon_set(o[k]) != _canon_set(n[k]):
            ev.append({"kind": kind, "key": k, "change": "revised", "fields": _changed_fields(o[k], n[k])})
    at_limit = bool(fetch_limit) and isinstance(new_rows, list) and len(new_rows) >= int(fetch_limit)
    for k in sorted(set(o) - set(n)):
        if (window_start and k < window_start) or at_limit:
            ev.append({"kind": kind, "key": k, "change": "window_evicted"})
        else:
            ev.append({"kind": kind, "key": k, "change": "removed", "fields": {"_rows": [_canon(o[k])[:200], None]}})
    return ev


def append_revision_events(events, at=None):
    """追加写事件账（带文件锁）；任何异常都吞掉，绝不影响刷新本身。"""
    if not events:
        return 0
    try:
        import fcntl
        os.makedirs(os.path.dirname(REVISION_LOG), exist_ok=True)
        ts = at or C.now_bj().isoformat(timespec="seconds")
        with open(REVISION_LOG, "a", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            for e in events:
                rec = dict(e)
                rec.setdefault("at", ts)
                fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
        return len(events)
    except Exception:
        return 0


def _get_json(url, timeout=30):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def refresh_one(sym, base_url):
    res = {"symbol": sym}
    revs = []

    def _note(kind, path, old_rows, new_rows, window_start=None, fetch_limit=None):
        try:
            for e in diff_rows(kind, old_rows, new_rows, window_start=window_start,
                               fetch_limit=fetch_limit):
                e["symbol"] = sym
                revs.append(e)
        except Exception:  # noqa: BLE001
            pass

    def _old_rows(path, wrapper):
        try:
            d = C.read_json(path, None)
            if d is None:
                return None
            return d.get("rows") if wrapper else d
        except Exception:  # noqa: BLE001
            return None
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
            vp = os.path.join(C.BASE, "cache", "val", f"{sym}.json")
            _note("val", vp, _old_rows(vp, True), rows, window_start=start)
            C.atomic_write_json(vp, {"count": len(rows), "rows": rows})
            res["val_n"] = len(rows)
    except Exception as e:
        res["val_err"] = str(e)[:100]
    # 2) forecast
    try:
        u = f"{base_url}/forecast?symbol={sym}&limit={FORECAST_LIMIT}"
        j = _get_json(u, timeout=30)
        data = j.get("data")
        if isinstance(data, list) and data:
            fp_ = os.path.join(C.BASE, "cache", "forecast", f"{sym}.json")
            _note("forecast", fp_, _old_rows(fp_, False), data, fetch_limit=FORECAST_LIMIT)
            C.atomic_write_json(fp_, data)
            res["fc_n"] = len(data)
    except Exception as e:
        res["fc_err"] = str(e)[:100]
    # 3) fundamentals（原始列表）
    try:
        os.makedirs(os.path.join(C.BASE, "cache", "fundamentals"), exist_ok=True)
        u = f"{base_url}/fundamentals?symbol={sym}&limit={FUNDAMENTALS_LIMIT}"
        j = _get_json(u, timeout=30)
        data = j.get("data")
        if isinstance(data, list) and data:
            fp_ = os.path.join(C.BASE, "cache", "fundamentals", f"{sym}.json")
            _note("fundamentals", fp_, _old_rows(fp_, False), data, fetch_limit=FUNDAMENTALS_LIMIT)
            C.atomic_write_json(fp_, data)
            res["fund_n"] = len(data)
    except Exception as e:
        res["fund_err"] = str(e)[:100]
    res["revisions"] = revs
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
        all_ev = [e for r in out for e in (r.get("revisions") or [])]
        events = [e for e in all_ev if e.get("change") in ("revised", "removed")]
        n_evicted = sum(1 for e in all_ev if e.get("change") == "window_evicted")
        n_rev = append_revision_events(events)
        C.atomic_write_json(REFRESH_STATE, {"last_date": today, "last_asof": asof,
                                            "n_symbols": len(u), "n_ok": ok_n,
                                            "duration_s": round(time.time() - t0, 1),
                                            "n_revisions": n_rev, "n_window_evicted": n_evicted,
                                            "at": C.now_bj().strftime("%Y-%m-%d %H:%M:%S")})
        return {"ok": True, "n_symbols": len(u), "n_ok": ok_n, "n_revisions": n_rev,
                "n_window_evicted": n_evicted}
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
