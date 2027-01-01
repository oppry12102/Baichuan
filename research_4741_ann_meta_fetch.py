#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公告元数据（cninfo 全字段：announcementType 官方类目码 / adjunctSize 正文 KB / columnId）
全历史宇宙取数（闻雷 4741，2027-01-01）。

要点（都踩过）：
  1) cninfo hisAnnouncement/query 在 pageSize>30 时**忽略 pageNum**（单请求硬上限 30 条）
     ⇒ 自管 pageSize=30 逐页翻到 hasMore=false / 无新 announcementId / 达 totalRecordNum。
  2) **必须覆盖 cache/membership.json 全历史宇宙（本例 510 只），不是当前 ctx 的 200 只**：
     只抓 200 只时历史截面覆盖率 2018 年 111/200 → 2026 年 189/200，任何全截面回测都被
     幸存者偏差美化（实测 6 个候选补全后 5 个塌 1 个反号）。
  3) 断点续：ann_meta/<sym>.json 已存在且 >100 字节则跳过；4 线程温和限速。
  4) 落盘 {sym, rows:[{id,date,hms,title,typ,col,pcol,kb}], total, got, start, end}；
     total==got 才算完整（本轮 510 只 / 578,508 条 / 0 截断）。
用法：python3 research_4741_ann_meta_fetch.py [OUT_DIR]
只读取数，不改平台代码。
"""
import json, os, sys, time, urllib.parse
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, '/data/share/stock-live/data_plane')
import arena_data as A

OUT = os.environ.get("ANN_META_OUT") or "/data/workspace/research/ann_meta"
CN = "http://www.cninfo.com.cn/new/hisAnnouncement/query"
HDR = {"Content-Type": "application/x-www-form-urlencoded",
       "Referer": "http://www.cninfo.com.cn/new/commonUrl?url=disclosure/list/notice"}
START, END = "2018-01-01", "2026-12-31"
_orgs = None

def orgs():
    global _orgs
    if _orgs is None:
        _orgs = {str(r.get("code")): (r.get("orgId") or "") for r in A._stock_list()}
    return _orgs

def page(code, mkt, pn):
    body = urllib.parse.urlencode({
        "pageNum": pn, "pageSize": 30, "column": "sse" if mkt == "SH" else "szse",
        "tabName": "fulltext", "stock": f"{code},{orgs().get(code,'')}",
        "seDate": f"{START}~{END}", "isHLtitle": "true"}).encode()
    return A._get(CN, data=body, headers=HDR)

def fetch(code, mkt, max_pages=120):
    rows, seen, pn, total = [], set(), 1, None
    while pn <= max_pages:
        j = page(code, mkt, pn)
        if total is None:
            total = int(j.get("totalRecordNum") or 0)
        anns = j.get("announcements") or []
        if not anns: break
        new = 0
        for a in anns:
            aid = a.get("announcementId")
            if aid in seen: continue
            seen.add(aid); new += 1
            t = a.get("announcementTime") or 0
            rows.append({"id": aid,
                         "date": time.strftime("%Y-%m-%d", time.gmtime(t / 1000 + 8 * 3600)),
                         "hms": time.strftime("%H:%M", time.gmtime(t / 1000 + 8 * 3600)),
                         "title": a.get("announcementTitle") or "",
                         "typ": a.get("announcementType") or "",
                         "col": a.get("columnId") or "",
                         "pcol": a.get("pageColumn") or "",
                         "kb": a.get("adjunctSize")})
        if not new or not j.get("hasMore"): break
        if total and len(seen) >= total: break
        pn += 1
        time.sleep(0.03)
    return rows, total, len(seen)

def work(sym):
    p = os.path.join(OUT, sym + ".json")
    if os.path.exists(p) and os.path.getsize(p) > 100:
        return (sym, "skip", 0)
    code, mkt = sym[2:], ("SH" if sym.startswith("sh") else "SZ")
    err = "?"
    for attempt in range(3):
        try:
            rows, total, got = fetch(code, mkt)
            if total and got < total * 0.98 and attempt < 2:
                time.sleep(3); continue
            tmp = p + ".tmp%d" % os.getpid()
            json.dump({"sym": sym, "rows": rows, "total": total, "got": got,
                       "start": START, "end": END}, open(tmp, "w"), ensure_ascii=False)
            os.replace(tmp, p)
            return (sym, "ok", len(rows))
        except Exception as e:
            err = "%s:%s" % (type(e).__name__, e)
            time.sleep(2 + 3 * attempt)
    return (sym, "err " + err, 0)

def main():
    os.makedirs(OUT, exist_ok=True)
    # 全历史宇宙（不是当前 ctx 的 200 只！）
    mem = json.load(open("/data/share/stock-live/cache/membership.json"))
    uni = sorted({s for v in mem.values() for s in v})
    print("universe(全历史 membership) =", len(uni), flush=True)
    t0 = time.time(); n_ok = n_err = 0
    with ThreadPoolExecutor(max_workers=4) as ex:
        for i, (sym, st, n) in enumerate(ex.map(work, uni)):
            if st.startswith("err"): n_err += 1; print("ERR", sym, st, flush=True)
            elif st == "ok": n_ok += 1
            if (i + 1) % 20 == 0:
                print("  %d/%d ok=%d err=%d elapsed=%.0fs" % (i + 1, len(uni), n_ok, n_err, time.time() - t0), flush=True)
    print("ALLDONE ok=%d err=%d elapsed=%.0fs" % (n_ok, n_err, time.time() - t0), flush=True)

if __name__ == "__main__":
    main()
