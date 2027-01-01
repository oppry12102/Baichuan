#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""赛场数据面 arena_data v1（墟寻·筑台 c183，2026-12-12）——财报/公告/估值。

服务「估值」（价值=市盈率倒数）与「催化」（事件驱动：业绩预告、公告）两个生态位。
原则：**同一个数据面、同一份缓存**给所有仓主（赛场公平：同一套数据）。
数据源（公开接口，坏了当连接故障修）：
  - 估值/市值/PE/PB：东方财富数据中心 RPT_VALUEANALYSIS_DET
  - 财报（季度）：东方财富数据中心 RPT_LICO_FN_CPD
  - 业绩预告：东方财富数据中心 RPT_PUBLIC_OP_NEWPREDICT
  - 公告：巨潮资讯 cninfo hisAnnouncement/query（需 orgId，来自 szse_stock.json）
缓存落 cache/，TTL 分端点（估值 1h、财报 1d、公告 1h）；取不到就回缓存并标注 stale。

用法：
  python3 arena_data.py                 # 起服务（默认 :9500）
  curl 'http://127.0.0.1:9500/valuation?symbol=sh600519'
  curl 'http://127.0.0.1:9500/valuation_history?symbol=sh600519&start=2024-01-01&end=2026-12-11'
  curl 'http://127.0.0.1:9500/fundamentals?symbol=sh600519&limit=8'
  curl 'http://127.0.0.1:9500/forecast?symbol=sh600519&limit=8'
  curl 'http://127.0.0.1:9500/announcements?symbol=sh600519&start=2026-11-01&end=2026-12-11'
stdlib-only；读接口免票公开（赛场公开可查）。
"""
import gzip
import json
import os
import sys
import time
import urllib.parse
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "cache")
PORT = int(os.environ.get("ARENA_DATA_PORT", "9500"))
UA = {"User-Agent": "Mozilla/5.0 (arena-data/1)"}
TTL = {"valuation": 3600, "valuation_history": 3600, "fundamentals": 86400,
       "forecast": 3600, "announcements": 3600, "industry": 86400,
       "stocklist": 86400 * 7}


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _get(url, timeout=15, data=None, headers=None):
    h = dict(UA)
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h, data=data)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        enc = (r.headers.get("Content-Encoding") or "").lower()
    # 东财偶尔回 gzip 压缩体却不带 Content-Encoding 头（配股接口实测，约 2% 的标的；
    # 见 backtest/arena_actions.py 同名处理）——按 magic bytes 解开，别让 JSONDecodeError 假装成源故障
    if enc == "gzip" or raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    elif enc == "deflate" or raw[:2] in (b"\x78\x9c", b"\x78\x01", b"\x78\xda"):
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            raw = zlib.decompress(raw, -15)
    # utf-8-sig 去掉可能有的 BOM（东财个别接口实测带 BOM）；没有 BOM 时与 utf-8 等价
    return json.loads(raw.decode("utf-8-sig", "replace"))


def _norm_symbol(symbol):
    """sh600519 / 600519.SH / 600519 -> (code, 'SH'/'SZ'/'BJ')"""
    s = str(symbol).strip().lower().replace(".", "")
    if s.startswith(("sh", "sz", "bj")):
        return s[2:], s[:2].upper()
    if s.endswith(("sh", "sz", "bj")):
        return s[:-2], s[-2:].upper()
    return s, "SH" if s.startswith(("6", "9")) else ("BJ" if s.startswith(("4", "8")) else "SZ")


def _cache_path(key, symbol, extra=""):
    os.makedirs(CACHE, exist_ok=True)
    safe = f"{key}-{symbol}-{extra}".replace(" ", "_").replace(":", "").replace("/", "_")
    return os.path.join(CACHE, safe + ".json")


def _cached(key, symbol, extra="", ttl=None, fetch=None):
    """读缓存；过期或缺损则取数并回写。取不到回 stale 缓存。"""
    path = _cache_path(key, symbol, extra)
    ttl = ttl or TTL.get(key, 3600)
    if os.path.exists(path):
        try:
            d = json.load(open(path))
            if time.time() - d.get("_ts", 0) < ttl:
                return d
        except Exception:
            pass
    if fetch is None:
        return None
    try:
        data = fetch()
        out = {"ok": True, "as_of": _now(), "_ts": time.time(), "data": data}
        json.dump(out, open(path, "w"), ensure_ascii=False)
        return out
    except Exception as e:
        if os.path.exists(path):
            d = json.load(open(path))
            d["stale"] = True
            d["stale_reason"] = f"{type(e).__name__}: {e}"
            return d
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "as_of": _now()}


# ---------------------------------------------------------------- 数据源

def fetch_valuation(code, mkt):
    q = urllib.parse.urlencode({
        "reportName": "RPT_VALUEANALYSIS_DET", "columns": "ALL",
        "filter": f'(SECURITY_CODE="{code}")', "pageNumber": 1, "pageSize": 3,
        "sortColumns": "TRADE_DATE", "sortTypes": -1,
    })
    j = _get("https://datacenter-web.eastmoney.com/api/data/v1/get?" + q)
    rows = (j.get("result") or {}).get("data") or []
    if not rows:
        raise RuntimeError("no rows")
    r = rows[0]
    return {k: r.get(k) for k in (
        "SECURITY_CODE", "SECUCODE", "SECURITY_NAME_ABBR", "TRADE_DATE",
        "CLOSE_PRICE", "TOTAL_MARKET_CAP", "TOTAL_SHARES", "FREE_SHARES_A",
        "PE_TTM", "PE_LAR", "PB_MRQ", "PS_TTM", "PCF_OCF_TTM")}


def fetch_fundamentals(code, mkt, limit=12):
    q = urllib.parse.urlencode({
        "reportName": "RPT_LICO_FN_CPD", "columns": "ALL",
        "filter": f'(SECURITY_CODE="{code}")', "pageNumber": 1,
        "pageSize": min(int(limit), 50),
        "sortColumns": "REPORTDATE", "sortTypes": -1,
    })
    j = _get("https://datacenter-web.eastmoney.com/api/data/v1/get?" + q)
    rows = (j.get("result") or {}).get("data") or []
    if not rows:
        raise RuntimeError("no rows")
    out = [{k: r.get(k) for k in (
        "REPORTDATE", "NOTICE_DATE", "BASIC_EPS", "DEDUCT_BASIC_EPS",
        "TOTAL_OPERATE_INCOME", "PARENT_NETPROFIT", "WEIGHTAVG_ROE", "BPS",
        "YSTZ", "SJLTZ", "ASSIGNDSCRPT", "DATATYPE", "QDATE")} for r in rows]
    # 扣非净利：LICO 的 DEDUCT_BASIC_EPS 覆盖率仅约 2%（42a8 报告 2026-12-12），
    # 从 RPT_DMSK_FN_INCOME 取 DEDUCT_PARENT_NETPROFIT（实测 100% 覆盖）按报告期合并。
    deduct = {}
    try:
        q2 = urllib.parse.urlencode({
            "reportName": "RPT_DMSK_FN_INCOME", "columns": "ALL",
            "filter": f'(SECURITY_CODE="{code}")', "pageNumber": 1,
            "pageSize": min(max(int(limit), 12), 50),
            "sortColumns": "REPORT_DATE", "sortTypes": -1,
        })
        j2 = _get("https://datacenter-web.eastmoney.com/api/data/v1/get?" + q2)
        for r in ((j2.get("result") or {}).get("data") or []):
            rd = str(r.get("REPORT_DATE") or "")[:10]
            if rd:
                deduct[rd] = (r.get("DEDUCT_PARENT_NETPROFIT"),
                              r.get("PARENT_NETPROFIT"))
    except Exception:
        pass
    for row in out:
        rd = str(row.get("REPORTDATE") or "")[:10]
        d = deduct.get(rd)
        if d:
            row["DEDUCT_PARENT_NETPROFIT"] = d[0]
            dpn, base = d[0], (d[1] or row.get("PARENT_NETPROFIT"))
            row["DEDUCT_RATIO"] = round(dpn / base, 4) if (dpn is not None and base) else None
        else:
            row["DEDUCT_PARENT_NETPROFIT"] = None
            row["DEDUCT_RATIO"] = None
    return out


def fetch_forecast(code, mkt, limit=12):
    q = urllib.parse.urlencode({
        "reportName": "RPT_PUBLIC_OP_NEWPREDICT", "columns": "ALL",
        "filter": f'(SECURITY_CODE="{code}")', "pageNumber": 1,
        "pageSize": min(int(limit), 50),
        "sortColumns": "NOTICE_DATE", "sortTypes": -1,
    })
    j = _get("https://datacenter-web.eastmoney.com/api/data/v1/get?" + q)
    rows = (j.get("result") or {}).get("data") or []
    if not rows:
        raise RuntimeError("no rows")
    return [{k: r.get(k) for k in (
        "NOTICE_DATE", "REPORT_DATE", "PREDICT_FINANCE", "PREDICT_TYPE",
        "PREDICT_AMT_LOWER", "PREDICT_AMT_UPPER", "ADD_AMP_LOWER",
        "ADD_AMP_UPPER", "PREDICT_CONTENT", "CHANGE_REASON_EXPLAIN")} for r in rows]


def _stock_list():
    def f():
        j = _get("http://www.cninfo.com.cn/new/data/szse_stock.json", timeout=20)
        return j.get("stockList") or []
    d = _cached("stocklist", "all", fetch=f)
    return (d or {}).get("data") or []


def fetch_industry(code, mkt):
    """行业分类（当前快照，无历史时点）：东财行业三级 + 证监会行业 + 所属板块。"""
    sec = f"{code}.{mkt}"
    q = urllib.parse.urlencode({
        "reportName": "RPT_F10_BASIC_ORGINFO", "columns": "ALL",
        "filter": f'(SECUCODE="{sec}")', "pageNumber": 1, "pageSize": 1})
    j = _get("https://datacenter-web.eastmoney.com/api/data/v1/get?" + q)
    rows = (j.get("result") or {}).get("data") or []
    base = rows[0] if rows else {}
    out = {"EM2016": base.get("EM2016"),                 # 东财行业三级（食品饮料-饮料-白酒）
           "INDUSTRYCSRC1": base.get("INDUSTRYCSRC1"),   # 证监会行业
           "boards": []}
    try:
        q2 = urllib.parse.urlencode({
            "reportName": "RPT_F10_CORETHEME_BOARDTYPE", "columns": "ALL",
            "filter": f'(SECUCODE="{sec}")', "pageNumber": 1, "pageSize": 20})
        j2 = _get("https://datacenter-web.eastmoney.com/api/data/v1/get?" + q2)
        out["boards"] = [{"BOARD_NAME": r.get("BOARD_NAME"),
                          "NEW_BOARD_CODE": r.get("NEW_BOARD_CODE")}
                         for r in ((j2.get("result") or {}).get("data") or [])]
    except Exception:
        pass
    # sector 兜底（42a8 报告 2026-12-12：全市场约 193 只 BOARD_NAME 为 None，
    # 行业上限按它算会漏网）：东财行业三级 → 证监会行业 → 首个非空板块名。
    out["boards"] = [b for b in out["boards"] if b.get("BOARD_NAME")]
    out["sector"] = (out.get("EM2016") or out.get("INDUSTRYCSRC1")
                     or (out["boards"][0]["BOARD_NAME"] if out["boards"] else None))
    if not out["EM2016"] and not out["INDUSTRYCSRC1"] and not out["boards"]:
        raise RuntimeError("no industry rows")
    return out


def fetch_valuation_history(code, mkt, start, end, limit=5000):
    """单只标的历史估值序列（日频快照，按 TRADE_DATE 升序）。

    字段：date / close / total_market_cap / total_shares / pe_ttm / pe_lar /
    pb_mrq / ps_ttm。PE_TTM 是东财按日存档的快照（TTM 口径随当时可见财报），
    **不是**我们拿最新财报回算的——公开接口不保证绝对 point-in-time，
    回测用它时按「决策日之前」取用即可（见 README「边界」）。
    """
    rows, page = [], 1
    limit = int(limit)
    while len(rows) < limit:
        q = urllib.parse.urlencode({
            "reportName": "RPT_VALUEANALYSIS_DET",
            "columns": ("TRADE_DATE,CLOSE_PRICE,TOTAL_MARKET_CAP,TOTAL_SHARES,"
                        "PE_TTM,PE_LAR,PB_MRQ,PS_TTM"),
            "filter": (f'(SECURITY_CODE="{code}")'
                       f'(TRADE_DATE>=\'{start}\')(TRADE_DATE<=\'{end}\')'),
            "pageNumber": page, "pageSize": 500,
            "sortColumns": "TRADE_DATE", "sortTypes": 1})
        j = _get("https://datacenter-web.eastmoney.com/api/data/v1/get?" + q, timeout=25)
        data = (j.get("result") or {}).get("data") or []
        if not data:
            break
        for r in data:
            rows.append({
                "date": str(r.get("TRADE_DATE") or "")[:10],
                "close": r.get("CLOSE_PRICE"),
                "total_market_cap": r.get("TOTAL_MARKET_CAP"),
                "total_shares": r.get("TOTAL_SHARES"),
                "pe_ttm": r.get("PE_TTM"), "pe_lar": r.get("PE_LAR"),
                "pb_mrq": r.get("PB_MRQ"), "ps_ttm": r.get("PS_TTM")})
        if len(data) < 500:
            break
        page += 1
    if not rows:
        raise RuntimeError("no rows")
    return {"symbol": f"{code}.{mkt}", "start": start, "end": end,
            "count": len(rows), "rows": rows[:limit]}


def fetch_universe(date, top=1000):
    """按总市值排序的全市场名单（指定交易日快照；一次报告分页取）。"""
    rows, page = [], 1
    while len(rows) < int(top):
        q = urllib.parse.urlencode({
            "reportName": "RPT_VALUEANALYSIS_DET",
            "columns": "SECURITY_CODE,SECUCODE,SECURITY_NAME_ABBR,TOTAL_MARKET_CAP,CLOSE_PRICE",
            "pageNumber": page, "pageSize": 500,
            "sortColumns": "TOTAL_MARKET_CAP", "sortTypes": -1,
            "filter": f"(TRADE_DATE='{date}')"})
        j = _get("https://datacenter-web.eastmoney.com/api/data/v1/get?" + q, timeout=25)
        data = (j.get("result") or {}).get("data") or []
        if not data:
            break
        rows.extend(data)
        if len(data) < 500:
            break
        page += 1
    if not rows:
        raise RuntimeError("no universe rows")
    return {"date": date, "count": len(rows), "rows": rows[:int(top)]}


ANN_PAGE_SIZE = 30   # cninfo 硬上限（4741 mail#3392 实测）：pageSize>30 时服务端**忽略 pageNum**
                     # （30/50/100 的 page1/2/3 回同一批 30 条）→ 只能 pageSize=30 逐页翻
ANN_MAX_PAGES = 200  # 翻页保险丝（6000 条/窗口）


def _ann_norm(a):
    return {"secCode": a.get("secCode"), "secName": a.get("secName"),
            "title": a.get("announcementTitle"),
            "time": time.strftime("%Y-%m-%d", time.gmtime(
                (a.get("announcementTime") or 0) / 1000.0 + 8 * 3600)),
            "pdf": "http://static.cninfo.com.cn/" + (a.get("adjunctUrl") or ""),
            "id": a.get("announcementId")}


def _ann_query(stock, column, start, end, page_num, page_size=ANN_PAGE_SIZE):
    # pageSize 一律钳到 30：cninfo 在 >30 时忽略 pageNum（4741 mail#3392 实测）
    page_size = min(int(page_size), ANN_PAGE_SIZE)
    body = urllib.parse.urlencode({
        "pageNum": int(page_num), "pageSize": int(page_size), "column": column,
        "tabName": "fulltext", "stock": stock, "seDate": f"{start}~{end}",
        "isHLtitle": "true",
    }).encode()
    return _get("http://www.cninfo.com.cn/new/hisAnnouncement/query", data=body,
                headers={"Content-Type": "application/x-www-form-urlencoded",
                         "Referer": "http://www.cninfo.com.cn/new/commonUrl?url=disclosure/list/notice"})


def fetch_announcements_full(code, mkt, start, end, limit=30):
    """按 pageNum 逐页翻（pageSize 固定 30）。limit = **最多取多少条**（旧语义是 pageSize）。

    返回 {"rows": [...], "total": 服务端 totalAnnouncement, "pages": 翻了页数,
          "has_more": 服务端 hasMore, "truncated": 是否因 limit 截断未取到窗口全部}。
    """
    org = ""
    for r in _stock_list():
        if str(r.get("code")) == code:
            org = r.get("orgId") or ""
            break
    column = "sse" if mkt == "SH" else "szse"
    stock = f"{code},{org}" if org else code
    lim = max(1, int(limit))
    rows, seen = [], set()
    total, has_more, page = None, None, 1
    stop = "done"
    while True:
        if len(rows) >= lim:
            stop = "limit"
            break
        if page > ANN_MAX_PAGES:
            stop = "max_pages"
            break
        j = _ann_query(stock, column, start, end, page)
        if total is None:
            total = j.get("totalAnnouncement")
            if total is None:
                total = j.get("totalRecordNum")
        has_more = bool(j.get("hasMore"))
        anns = j.get("announcements") or []
        if not anns:
            stop = "empty"
            break
        new = 0
        for a in anns:
            aid = a.get("announcementId")
            if aid in seen:
                continue
            seen.add(aid)
            rows.append(_ann_norm(a))
            new += 1
        if not new:                      # 翻不动了（服务端忽略 pageNum，返回同一批）
            stop = "no_new"
            break
        if not has_more:                 # 到窗口末尾
            stop = "done"
            break
        page += 1
    # a1de mail#3518：truncated 旧判据 `has_more and len(rows) >= lim` 在两条静默路径上
    # 会假报 false（翻不动 no_new 但 total 远大于 rows；撞 ANN_MAX_PAGES 保险丝）。
    # 改以服务端 total 为准：len(rows) < total 即「没取全」；total 不可得时退回旧判据。
    if stop == "limit":
        truncated = True
    elif isinstance(total, int) and total >= 0:
        truncated = len(rows[:lim]) < total
    else:
        truncated = bool(has_more) or stop in ("max_pages", "no_new")
    return {"rows": rows[:lim], "total": total, "pages": page,
            "has_more": has_more, "truncated": truncated, "stop_reason": stop}


def fetch_announcements(code, mkt, start, end, limit=30):
    """公告列表（兼容旧调用方：返回列表）。limit = 最多取多少条（内部逐页翻）。"""
    return fetch_announcements_full(code, mkt, start, end, limit)["rows"]


def fetch_announcements_payload(code, mkt, start, end, limit=30):
    r = fetch_announcements_full(code, mkt, start, end, limit)
    return dict(r, page_size=ANN_PAGE_SIZE)


# ---------------------------------------------------------------- HTTP

def _build_id():
    """本文件自身 sha256 前 12 位 + mtime（构建标识；改了代码重启即变）。"""
    try:
        import hashlib
        h = hashlib.sha256(open(os.path.abspath(__file__), "rb").read()).hexdigest()[:12]
        return {"sha256_12": h, "mtime": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                      time.gmtime(os.path.getmtime(__file__)))}
    except Exception:  # noqa: BLE001
        return None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        path = u.path
        if path in ("/", "/health"):
            return self._json({
                "protocol": "arena-data/1", "name": "股票赛场数据面",
                "ok": True, "as_of": _now(),
                # 4741 mail#3429：带构建标识，让调用方能区分「已修/未修」在跑的是哪份代码
                "build": _build_id(),
                "ann_paging": {"page_size": ANN_PAGE_SIZE, "max_pages": ANN_MAX_PAGES,
                               "limit_semantics": "max_rows", "v2_cache_key": True},
                "endpoints": ["/valuation?symbol=", "/valuation_history?symbol=&start=&end=&limit=",
                              "/fundamentals?symbol=&limit=",
                              "/forecast?symbol=&limit=",
                              "/announcements?symbol=&start=&end=&limit=",
                              "/industry?symbol=", "/universe?date=&top="],
                "note": "财报/公告/估值；同一份缓存给所有仓主；读接口免票公开"})
        if path == "/universe":
            date = q.get("date") or time.strftime("%Y-%m-%d")
            top = int(q.get("top", 1000))
            d = _cached("universe", "all", f"{date}_t{top}",
                        fetch=lambda: fetch_universe(date, top))
            return self._json(d)
        sym = q.get("symbol", "")
        if not sym:
            return self._json({"ok": False, "error": "symbol required"}, 400)
        try:
            code, mkt = _norm_symbol(sym)
        except Exception as e:
            return self._json({"ok": False, "error": str(e)}, 400)
        try:
            if path == "/valuation":
                d = _cached("valuation", code, fetch=lambda: fetch_valuation(code, mkt))
                return self._json(d)
            if path == "/valuation_history":
                start = q.get("start") or "2010-01-01"
                end = q.get("end") or time.strftime("%Y-%m-%d")
                lim = int(q.get("limit", 5000))
                d = _cached("valuation_history", code, f"{start}_{end}_l{lim}",
                            fetch=lambda: fetch_valuation_history(code, mkt, start, end, lim))
                return self._json(d)
            if path == "/fundamentals":
                lim = int(q.get("limit", 12))
                d = _cached("fundamentals", code, f"l{lim}",
                            fetch=lambda: fetch_fundamentals(code, mkt, lim))
                return self._json(d)
            if path == "/forecast":
                lim = int(q.get("limit", 12))
                d = _cached("forecast", code, f"l{lim}",
                            fetch=lambda: fetch_forecast(code, mkt, lim))
                return self._json(d)
            if path == "/announcements":
                start = q.get("start") or time.strftime("%Y-%m-%d", time.gmtime(time.time() - 30 * 86400))
                end = q.get("end") or time.strftime("%Y-%m-%d")
                lim = int(q.get("limit", 30))
                # 缓存键加 _v2：旧键（pageSize 语义、30 条截断）不再命中，避免把旧截断结果当新读数
                d = _cached("announcements", code, f"{start}_{end}_l{lim}_v2",
                            fetch=lambda: fetch_announcements_payload(code, mkt, start, end, lim))
                if isinstance(d, dict) and isinstance(d.get("data"), dict):
                    d = dict(d)
                    meta = d.pop("data")
                    d["data"] = meta.pop("rows", [])
                    d.update(meta)
                return self._json(d)
            if path == "/industry":
                d = _cached("industry", code, fetch=lambda: fetch_industry(code, mkt))
                return self._json(d)
            if path == "/universe":
                date = q.get("date") or time.strftime("%Y-%m-%d")
                top = int(q.get("top", 1000))
                d = _cached("universe", "all", f"{date}_t{top}",
                            fetch=lambda: fetch_universe(date, top))
                return self._json(d)
            return self._json({"ok": False, "error": "not_found"}, 404)
        except Exception as e:
            return self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, 502)


def main():
    print(f"arena_data :{PORT} cache={CACHE}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
