#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""增量拉取 universe 公告标题 → 写入 4741 两信号 local_state/ann_supp.json（v2）。

背景（2027-01-01 发现）：共享公告库 /data/share/d624/{ann,ev} 最后写入 2026-12-30 21:48，
其维护者「闻笛 d624」不在新「活水信号池」舰队里 → 库已冻结。我的两条信号
（4741__evt_first / 4741__evt_subst）若只读 d624，将永远看不到 12-31 及以后的公告。
本脚本用平台 data_plane 的 cninfo 取数（同源、已逐条对照一致）增量回补公告标题，
按 (date,title) 去重后写入两信号目录 local_state/ann_supp.json（{sym: [[date,title], ...]}）。

v2（2027-01-01 晚）相对 v1 的三处加固：
  1) **自己分页**（pageSize=30 逐页翻）。实测 cninfo hisAnnouncement/query 在 pageSize>30 时
     **忽略 pageNum**（ps=50 时第 1/2/3 页返回完全相同的 30 条；ps=30 时三页互不相同）。
     v1 调 arena_data.fetch_announcements(..., limit=60) → 内部 pageSize=min(60,50)=50、
     pageNum=1 ⇒ 任何窗口每只股票**只拿到最新 30 条**，窗口变长就静默截断。
     v2 逐页翻到 hasMore=false / 无新 id / 达到 totalRecordNum，并对「翻页失效」显式告警。
  2) **覆盖推进状态** local_state/ann_supp_state.json：只有当本轮 universe 内**全部**股票
     拉取成功且无截断，才把 covered_through 推到窗口末日；否则保持不动（下轮重拉同一窗口），
     避免某只股票网络失败后 start 前移、缺口永久漏掉。
  3) **窗口末日按北京日期正确计算**（v1 用 localtime(+8h)，容器 TZ 已是 Asia/Shanghai →
     多算一天，covered_through 被推到未来日；叠加 2 天重叠窗口后即使如此也不会漏）。
  4) **d624 缺文件的股票自动回补长历史**（cap 40 页≈1200 条）：新股进入 universe 而 d624
     没有它的 ann 文件时，信号的「首次披露」判定会把它每条公告都当首发 → 分数失真。
     今天 universe 200 只全部有 d624 文件，故此分支零触发、零影响。
     长历史回补若被 40 页上限截断 → 该股记入 state.backfill_pending 下轮重拉，
     **不阻塞**增量窗口的 covered_through 推进（否则会天天卡在同一窗口）。

点时纪律：文件是「只追加」的全量标题表，信号侧读取后仍严格按 date < asof 过滤
（与 d624 同口径），补进来也不会引入未来信息；未来函数对照自检可复验。
不改平台代码：仍复用 data_plane.arena_data 的 _get/_stock_list（只读），不写 data_plane。
"""
import datetime
import json
import os
import sys
import time
import urllib.parse

_HOME = os.environ.get("STOCK_LIVE_HOME") or "/data/share/stock-live"
for _cand in ("/data/share/stock-live/data_plane", os.path.join(_HOME, "data_plane"),
              "/home/oppry/work/xusi/share/stock-live/data_plane"):
    if os.path.isdir(_cand):
        sys.path.insert(0, _cand)
        break
import arena_data as A  # noqa: E402

SUPP_NAME = "ann_supp.json"
STATE_NAME = "ann_supp_state.json"
SIGNAL_DIRS = [
    "/data/share/stock-live/signals/4741__evt_first",
    "/data/share/stock-live/signals/4741__evt_subst",
]
_D624_ANN_CANDS = ["/data/share/d624/ann",
                     os.path.join(os.path.dirname(_HOME.rstrip("/")), "d624", "ann"),
                     "/home/oppry/work/xusi/share/d624/ann"]
D624_ANN = next((c for c in _D624_ANN_CANDS if os.path.isdir(c)), _D624_ANN_CANDS[0])
DEFAULT_START = "2026-12-31"
PAGE_SIZE = 30          # cninfo 实测上限；>30 会忽略 pageNum
MAX_PAGES = 40          # 每只股票每窗口最多翻 40 页（≈1200 条）
BACKFILL_START = "2018-01-01"
OVERLAP_DAYS = 2        # 每轮窗口向前重叠天数（去重后无害）
LOG_PATH = os.environ.get("ANN_SUPP_LOG") or (
    "/data/workspace/research/ann_supp_fetch_log.jsonl"
    if os.path.isdir("/data/workspace/research")
    else os.path.join(SIGNAL_DIRS[0], "local_state", "ann_supp_fetch_log.jsonl"))
CNINFO_URL = "http://www.cninfo.com.cn/new/hisAnnouncement/query"
CNINFO_HEADERS = {
    "Content-Type": "application/x-www-form-urlencoded",
    "Referer": "http://www.cninfo.com.cn/new/commonUrl?url=disclosure/list/notice",
}

_ORGS = None


def norm(sym):
    if sym.startswith("sh"):
        return sym[2:], "SH"
    if sym.startswith("sz"):
        return sym[2:], "SZ"
    return sym[2:], "BJ"


def bj_today():
    """北京日期（不依赖容器 TZ：容器 TZ 已是 Asia/Shanghai 时，v1 的 localtime(+8h) 会多算一天）。"""
    return (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)).date().isoformat()


def orgs():
    global _ORGS
    if _ORGS is None:
        _ORGS = {str(r.get("code")): (r.get("orgId") or "") for r in A._stock_list()}
    return _ORGS


def latest_ctx_path():
    d = "/data/share/stock-live/state/ctx"
    cands = sorted(f for f in os.listdir(d) if f.startswith("ctx_") and f.endswith(".json"))
    return os.path.join(d, cands[-1])


def load_json(path, default):
    try:
        return json.load(open(path))
    except Exception:
        return default


def atomic_write(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o644)
    except Exception:
        pass


def _page(code, mkt, start, end, page):
    column = "sse" if mkt == "SH" else "szse"
    org = orgs().get(code, "")
    stock = f"{code},{org}" if org else code
    body = urllib.parse.urlencode({
        "pageNum": page, "pageSize": PAGE_SIZE, "column": column, "tabName": "fulltext",
        "stock": stock, "seDate": f"{start}~{end}", "isHLtitle": "true",
    }).encode()
    return A._get(CNINFO_URL, data=body, headers=CNINFO_HEADERS)


def fetch_all(code, mkt, start, end, max_pages=MAX_PAGES):
    """分页拉全窗口公告。返回 (rows, info)。rows=[{date,title,id}], info 含截断/翻页失效标志。"""
    rows, ids = [], set()
    total = None
    paging_broken = False
    truncated = False
    pages = 0
    for page in range(1, max_pages + 1):
        j = _page(code, mkt, start, end, page)
        pages += 1
        if total is None:
            total = int(j.get("totalRecordNum") or 0)
        anns = j.get("announcements") or []
        if not anns:
            break
        new = 0
        for a in anns:
            aid = a.get("announcementId")
            if aid in ids:
                continue
            ids.add(aid)
            d = time.strftime("%Y-%m-%d", time.gmtime((a.get("announcementTime") or 0) / 1000.0 + 8 * 3600))
            t = a.get("announcementTitle") or ""
            if not d or not t or d < start:
                continue
            rows.append({"date": d, "title": t, "id": aid})
            new += 1
        if page > 1 and new == 0:
            # 翻页失效（服务端忽略 pageNum）或已到末页
            if total and len(ids) < total and len(anns) == PAGE_SIZE:
                paging_broken = True
            break
        if not j.get("hasMore"):
            break
        if total and len(ids) >= total:
            break
        time.sleep(0.05)
    if total and len(ids) < total:
        truncated = True
    return rows, {"total": total, "fetched_ids": len(ids), "pages": pages,
                  "truncated": truncated, "paging_broken": paging_broken}


def fetch_retry(code, mkt, start, end, tries=3):
    last = None
    for i in range(tries):
        try:
            return fetch_all(code, mkt, start, end) + (None,)
        except Exception as e:  # noqa: BLE001
            last = "%s: %s" % (type(e).__name__, e)
            time.sleep(2 + 3 * i)
    return [], {"total": None, "fetched_ids": 0, "pages": 0, "truncated": False,
                "paging_broken": False}, last


def main(start=None):
    ctxp = latest_ctx_path()
    uni = json.load(open(ctxp))["universe"]
    state_path = os.path.join(SIGNAL_DIRS[0], "local_state", STATE_NAME)
    state = load_json(state_path, {}) or {}
    cur = load_json(os.path.join(SIGNAL_DIRS[0], "local_state", SUPP_NAME), {}) or {}
    pending = set(state.get("backfill_pending") or [])
    covered = state.get("covered_through")
    end = bj_today()
    if start is None:
        # 覆盖窗口留 2 天重叠：按 (date,title) 去重，重复拉无害；可防「当天晚些时候才披露、
        # 上一轮已跑过」的公告被 covered_through 前移永久跳过。
        start = DEFAULT_START
        if covered:
            try:
                start = max(DEFAULT_START, (datetime.date.fromisoformat(covered)
                                            - datetime.timedelta(days=OVERLAP_DAYS)).isoformat())
            except Exception:
                start = covered
    if start > end:
        print("window %s..%s 为空（covered_through 已是今天）" % (start, end), flush=True)
        return 0
    print("window %s..%s  universe=%d  have_stocks=%d  covered_through=%s"
          % (start, end, len(uni), len(cur), covered), flush=True)

    added = 0
    errors, truncated_syms, backfilled = [], [], []
    still_pending = set()
    t0 = time.time()
    for i, sym in enumerate(uni):
        code, mkt = norm(sym)
        win_start = start
        is_backfill = (not os.path.exists(os.path.join(D624_ANN, sym + ".json"))) or (sym in pending)
        # d624 没有该股 ann 文件（或上轮长历史回补被截断）→ 拉长历史（新股进 universe 的失真防护）
        if is_backfill:
            win_start = BACKFILL_START
            backfilled.append(sym)
        rows, info, err = fetch_retry(code, mkt, win_start, end)
        if err:
            errors.append((sym, err))
            print("ERR", sym, err, flush=True)
            if is_backfill:
                still_pending.add(sym)
            continue
        bad = bool(info.get("truncated") or info.get("paging_broken"))
        if bad:
            print("WARN truncated/paging", sym, info, flush=True)
            if is_backfill:
                # 长历史回补被截断：只把该股留在待办，不阻塞增量窗口的覆盖推进
                still_pending.add(sym)
            else:
                truncated_syms.append((sym, info))
        old = cur.setdefault(sym, [])
        seen = {(a[0], a[1]) for a in old}
        for r in rows:
            key = (r["date"], r["title"])
            if key in seen:
                continue
            seen.add(key)
            old.append([r["date"], r["title"]])
            added += 1
        old.sort()
        if (i + 1) % 50 == 0:
            print("  fetched %d/%d elapsed=%.0fs added=%d" % (i + 1, len(uni), time.time() - t0, added), flush=True)

    ok_all = (not errors) and (not truncated_syms)
    new_covered = end if ok_all else covered
    state = {"covered_through": new_covered, "last_run_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
             "last_window": [start, end], "universe": len(uni), "added": added,
             "errors": len(errors), "truncated": len(truncated_syms), "backfilled": backfilled,
             "backfill_pending": sorted(still_pending)}
    if added or not os.path.exists(os.path.join(SIGNAL_DIRS[0], "local_state", SUPP_NAME)):
        for sd in SIGNAL_DIRS:
            os.makedirs(os.path.join(sd, "local_state"), exist_ok=True)
            atomic_write(os.path.join(sd, "local_state", SUPP_NAME), cur)
    for sd in SIGNAL_DIRS:
        os.makedirs(os.path.join(sd, "local_state"), exist_ok=True)
        atomic_write(os.path.join(sd, "local_state", STATE_NAME), state)
    try:
        with open(LOG_PATH, "a") as f:
            f.write(json.dumps(state, ensure_ascii=False) + "\n")
    except Exception:
        pass
    print("added %d rows; stocks_with_rows=%d total_rows=%d; errors=%d truncated=%d backfilled=%d "
          "backfill_pending=%d; covered_through %s -> %s"
          % (added, sum(1 for v in cur.values() if v), sum(len(v) for v in cur.values()),
             len(errors), len(truncated_syms), len(backfilled), len(still_pending), covered, new_covered), flush=True)
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else None))
