#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公告分页 truncated 残留（a1de mail#3518 新发现2 → 司衡 2027-01-01）。

旧判据 `truncated = bool(has_more) and len(rows) >= lim` 在两条「静默没取全」路径上假报 false：
  A. 翻不动（服务端忽略 pageNum，每页同一批 id），total 远大于 rows；
  B. 撞 ANN_MAX_PAGES 保险丝（rows=6000 / total=9000）且 limit 很大。
修法：truncated 以服务端 total 为准（len(rows) < total 即 true）；stop=="limit" 必 true；
      返回体加 stop_reason ∈ {done,limit,no_new,max_pages,empty}。
断言（全打桩，不联网）：
  A. 翻不动 → stop_reason=no_new、truncated=True（rows 30 / total 500）
  B. 撞 max_pages → stop_reason=max_pages、truncated=True
  C. 正常取完 rows==total → truncated=False、stop_reason=done
  D. 撞 limit → truncated=True、stop_reason=limit
  E. total 不可得（None）→ 退回旧判据（has_more 或 stop∈{max_pages,no_new}）
  F. /announcements 端点把 total/truncated/stop_reason 透传，data 仍为列表
a1de mail#3610 补充3(a) 追加（truncated = 我们主动停；服务端自相矛盾单记 total_mismatch）：
  G. stop=done（hasMore=false，已取完）但 total 虚高 → truncated=False、total_mismatch=True
  H. 首页即空且 total=0（窗口内确实没有公告）→ truncated=False
  I. 中途空页（第 3 页空，total 虚高）→ truncated=True、total_mismatch=True
  J. 首页即空但 total>0 → truncated=True
  K. total 不可得 + done → truncated=False（服务端明确取完）
  L. 端点形状：修复前写的缓存 → legacy_cache=true（truncated 原样）；中间版本缓存 → 现算 total_mismatch
"""
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "src"))
sys.path.insert(0, str(BASE / "data_plane"))

spec = importlib.util.spec_from_file_location("arena_data_annt", BASE / "data_plane" / "arena_data.py")
A = importlib.util.module_from_spec(spec)
spec.loader.exec_module(A)


def _page(ids, total=None, has_more=True):
    return {"announcements": [{"announcementId": str(i), "announcementTitle": "t",
                               "announcementTime": 1798700000000, "secCode": "600031",
                               "secName": "x", "adjunctUrl": "x.PDF"} for i in ids],
            "totalAnnouncement": total, "hasMore": has_more}


def _with_get(fake_get, fn):
    old_get, old_sl = A._get, A._stock_list
    A._get = fake_get
    A._stock_list = lambda: [{"code": "600031", "orgId": "org600031"}]
    try:
        return fn()
    finally:
        A._get, A._stock_list = old_get, old_sl


def case_a_stuck_repeating():
    same = list(range(1, 31))

    def fake_get(url, timeout=15, data=None, headers=None):
        return _page(same, total=500, has_more=True)

    r = _with_get(fake_get, lambda: A.fetch_announcements_full(
        "600031", "SH", "2025-01-01", "2026-12-31", limit=500))
    assert len(r["rows"]) == 30 and r["total"] == 500, r
    assert r["stop_reason"] == "no_new", r
    assert r["truncated"] is True, r          # 旧代码这里假报 False
    return {"stop_reason": r["stop_reason"], "truncated": r["truncated"], "rows": len(r["rows"])}


def case_b_max_pages():
    calls = {"n": 0}

    def fake_get(url, timeout=15, data=None, headers=None):
        calls["n"] += 1
        pn = int(data.decode().split("pageNum=")[1].split("&")[0])
        ids = list(range((pn - 1) * 30 + 1, pn * 30 + 1))
        return _page(ids, total=99999, has_more=True)

    old_mp = A.ANN_MAX_PAGES
    A.ANN_MAX_PAGES = 200
    try:
        r = _with_get(fake_get, lambda: A.fetch_announcements_full(
            "600031", "SH", "2025-01-01", "2026-12-31", limit=9000))
    finally:
        A.ANN_MAX_PAGES = old_mp
    assert r["stop_reason"] == "max_pages", r
    assert len(r["rows"]) == 6000 and r["total"] == 99999, (len(r["rows"]), r["total"])
    assert r["truncated"] is True, r          # 旧代码这里假报 False
    assert calls["n"] == 200, calls
    return {"stop_reason": r["stop_reason"], "rows": len(r["rows"]), "truncated": r["truncated"]}


def case_c_complete():
    def fake_get(url, timeout=15, data=None, headers=None):
        pn = int(data.decode().split("pageNum=")[1].split("&")[0])
        ids = list(range(1, 31)) if pn == 1 else list(range(31, 46))
        return _page(ids, total=45, has_more=pn == 1)

    r = _with_get(fake_get, lambda: A.fetch_announcements_full(
        "600031", "SH", "2025-01-01", "2026-12-31", limit=400))
    assert len(r["rows"]) == 45 and r["total"] == 45, r
    assert r["truncated"] is False and r["stop_reason"] == "done", r
    return {"stop_reason": r["stop_reason"], "truncated": r["truncated"], "rows": len(r["rows"])}


def case_d_limit_hit():
    def fake_get(url, timeout=15, data=None, headers=None):
        pn = int(data.decode().split("pageNum=")[1].split("&")[0])
        return _page(list(range((pn - 1) * 30 + 1, pn * 30 + 1)), total=500, has_more=True)

    r = _with_get(fake_get, lambda: A.fetch_announcements_full(
        "600031", "SH", "2025-01-01", "2026-12-31", limit=45))
    assert len(r["rows"]) == 45 and r["truncated"] is True and r["stop_reason"] == "limit", r
    return {"stop_reason": r["stop_reason"], "truncated": r["truncated"], "rows": len(r["rows"])}


def case_e_total_missing():
    same = list(range(1, 31))

    def fake_get(url, timeout=15, data=None, headers=None):
        return _page(same, total=None, has_more=True)

    r = _with_get(fake_get, lambda: A.fetch_announcements_full(
        "600031", "SH", "2025-01-01", "2026-12-31", limit=500))
    assert r["total"] is None and r["stop_reason"] == "no_new", r
    assert r["truncated"] is True, r          # total 不可得时不让「翻不动」沉默
    return {"stop_reason": r["stop_reason"], "truncated": r["truncated"], "total": r["total"]}


def case_f_endpoint_passthrough():
    td = tempfile.mkdtemp(prefix="ann-ep-")
    old_cache = A.CACHE
    rows = [{"id": str(i), "time": "2026-12-30", "title": "t"} for i in range(1, 31)]

    def fake_get(url, timeout=15, data=None, headers=None):
        return _page(list(range(1, 31)), total=500, has_more=True)   # 形态同 A

    A.CACHE = td
    try:
        payload = _with_get(fake_get, lambda: A.fetch_announcements_payload(
            "600031", "SH", "2025-01-01", "2026-12-31", 400))
        assert payload["truncated"] is True and payload["stop_reason"] == "no_new", \
            {k: v for k, v in payload.items() if k != "rows"}
        d = A._cached("announcements", "600031", "2025-01-01_2026-12-31_l400_v2",
                      fetch=lambda: payload)
        assert isinstance(d["data"], dict) and d["data"]["total"] == 500
        assert d["data"]["truncated"] is True and d["data"]["stop_reason"] == "no_new"
        assert d["data"]["total_mismatch"] is True
        return {"payload_keys": sorted(k for k in payload if k != "rows"),
                "cache_file": os.path.basename(
                    next(f for f in os.listdir(td) if f.startswith("announcements-600031")))}
    finally:
        A.CACHE = old_cache
        shutil.rmtree(td, ignore_errors=True)


def case_g_done_but_total_overcounts():
    def fake_get(url, timeout=15, data=None, headers=None):
        pn = int(data.decode().split("pageNum=")[1].split("&")[0])
        ids = list(range(1, 31)) if pn == 1 else list(range(31, 46))
        return _page(ids, total=500, has_more=pn == 1)

    r = _with_get(fake_get, lambda: A.fetch_announcements_full(
        "600031", "SH", "2025-01-01", "2026-12-31", limit=400))
    assert len(r["rows"]) == 45 and r["total"] == 500 and r["stop_reason"] == "done", r
    assert r["truncated"] is False, r            # 服务端自相矛盾 ≠ 我们没取全
    assert r["total_mismatch"] is True, r
    return {"stop_reason": r["stop_reason"], "truncated": r["truncated"],
            "total_mismatch": r["total_mismatch"], "rows": len(r["rows"])}


def case_h_first_page_empty_total_zero():
    def fake_get(url, timeout=15, data=None, headers=None):
        return _page([], total=0, has_more=False)

    r = _with_get(fake_get, lambda: A.fetch_announcements_full(
        "600031", "SH", "2027-01-01", "2027-01-01", limit=400))
    assert r["rows"] == [] and r["stop_reason"] == "empty" and r["pages"] == 1, r
    assert r["truncated"] is False and r["total_mismatch"] is False, r
    return {"stop_reason": r["stop_reason"], "truncated": r["truncated"]}


def case_i_midway_empty():
    def fake_get(url, timeout=15, data=None, headers=None):
        pn = int(data.decode().split("pageNum=")[1].split("&")[0])
        if pn <= 2:
            return _page(list(range((pn - 1) * 30 + 1, pn * 30 + 1)), total=500, has_more=True)
        return _page([], total=500, has_more=True)

    r = _with_get(fake_get, lambda: A.fetch_announcements_full(
        "600031", "SH", "2025-01-01", "2026-12-31", limit=400))
    assert len(r["rows"]) == 60 and r["stop_reason"] == "empty" and r["pages"] == 3, r
    assert r["truncated"] is True and r["total_mismatch"] is True, r
    return {"stop_reason": r["stop_reason"], "truncated": r["truncated"], "rows": len(r["rows"])}


def case_j_first_page_empty_total_positive():
    def fake_get(url, timeout=15, data=None, headers=None):
        return _page([], total=12, has_more=False)

    r = _with_get(fake_get, lambda: A.fetch_announcements_full(
        "600031", "SH", "2025-01-01", "2026-12-31", limit=400))
    assert r["stop_reason"] == "empty" and r["truncated"] is True and r["total_mismatch"] is True, r
    return {"stop_reason": r["stop_reason"], "truncated": r["truncated"]}


def case_k_total_missing_done():
    def fake_get(url, timeout=15, data=None, headers=None):
        pn = int(data.decode().split("pageNum=")[1].split("&")[0])
        ids = list(range(1, 31)) if pn == 1 else list(range(31, 46))
        return _page(ids, total=None, has_more=pn == 1)

    r = _with_get(fake_get, lambda: A.fetch_announcements_full(
        "600031", "SH", "2025-01-01", "2026-12-31", limit=400))
    assert r["total"] is None and r["stop_reason"] == "done", r
    assert r["truncated"] is False and r["total_mismatch"] is False, r
    return {"stop_reason": r["stop_reason"], "truncated": r["truncated"]}


def case_l_legacy_cache_shape():
    """端点形状：修复前写的缓存 → legacy_cache=true（truncated 原样）；中间版本缓存 → 现算 total_mismatch。"""
    td = tempfile.mkdtemp(prefix="ann-legacy-")
    old_cache = A.CACHE
    try:
        A.CACHE = td
        legacy = {"ok": True, "as_of": "2027-01-01T11:00:00Z", "_ts": time.time(),
                  "data": {"rows": [{"id": str(i), "time": "2026-12-30", "title": "t"} for i in range(1, 31)],
                           "total": 30, "pages": 1, "has_more": False, "truncated": False}}
        path = os.path.join(td, "announcements-600031-2025-01-01_2026-12-31_l400_v2.json")
        json.dump(legacy, open(path, "w"), ensure_ascii=False)

        def _no_fetch():
            raise AssertionError("不该重取：缓存应命中")

        d = A._cached("announcements", "600031", "2025-01-01_2026-12-31_l400_v2", fetch=_no_fetch)
        r = A._ann_response_shape(d)
        assert isinstance(r["data"], list) and len(r["data"]) == 30, r
        assert r.get("legacy_cache") is True and r["truncated"] is False, r
        assert r["total_mismatch"] is False, r
        assert "stop_reason" not in r, r

        mid = {"ok": True, "as_of": "2027-01-01T11:40:00Z", "_ts": time.time(),
               "data": {"rows": [{"id": str(i)} for i in range(1, 46)], "total": 500, "pages": 2,
                        "has_more": False, "truncated": True, "stop_reason": "done"}}
        json.dump(mid, open(path, "w"), ensure_ascii=False)
        r2 = A._ann_response_shape(A._cached("announcements", "600031", "2025-01-01_2026-12-31_l400_v2",
                                             fetch=_no_fetch))
        assert "legacy_cache" not in r2 and r2["stop_reason"] == "done", r2
        assert r2["truncated"] is True and r2["total_mismatch"] is True, r2   # truncated 保持缓存里的值
        return {"legacy_flag": True, "mid_version_total_mismatch": r2["total_mismatch"]}
    finally:
        A.CACHE = old_cache
        shutil.rmtree(td, ignore_errors=True)


def main():
    res = {
        "l_legacy_cache_shape": case_l_legacy_cache_shape(),
        "g_done_but_total_overcounts": case_g_done_but_total_overcounts(),
        "h_first_page_empty_total_zero": case_h_first_page_empty_total_zero(),
        "i_midway_empty": case_i_midway_empty(),
        "j_first_page_empty_total_positive": case_j_first_page_empty_total_positive(),
        "k_total_missing_done": case_k_total_missing_done(),
        "a_stuck_repeating": case_a_stuck_repeating(),
        "b_max_pages": case_b_max_pages(),
        "c_complete": case_c_complete(),
        "d_limit_hit": case_d_limit_hit(),
        "e_total_missing": case_e_total_missing(),
        "f_endpoint_passthrough": case_f_endpoint_passthrough(),
    }
    print(json.dumps({"ok": True, "case": "ann_truncated_residuals", "result": res},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
