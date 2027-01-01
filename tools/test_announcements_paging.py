#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公告分页修复（4741 mail#3392/#3417：cninfo pageSize>30 时忽略 pageNum → 每窗口只回最新 30 条）。

锚四条（全部打桩，不联网）：
  A. _ann_query 永远发 pageSize=30（>30 会被服务端忽略 pageNum）；
  B. fetch_announcements_full 按 pageNum 逐页翻、去重、limit=「最多多少条」语义，
     返回 total/pages/has_more/truncated；
  C. 翻不动（同页重复 id）立刻停，不无限翻；
  D. /announcements 端点缓存键带 _v2（旧截断缓存不再命中），返回体 data 仍为列表、
     顶层带 total/truncated/pages/has_more（对旧调用方向后兼容）；
  E. src/arena_actions._announcements 默认 limit=400，且截断时留痕（_ANN_LAST.truncated）。
"""
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "src"))
sys.path.insert(0, str(BASE / "data_plane"))

spec = importlib.util.spec_from_file_location("arena_data_ut", BASE / "data_plane" / "arena_data.py")
A = importlib.util.module_from_spec(spec)
spec.loader.exec_module(A)


def _fake_page(rows, total=None, has_more=True):
    return {"announcements": rows, "totalAnnouncement": total if total is not None else len(rows),
            "hasMore": has_more}


def test_page_size_fixed_30():
    calls = []

    def fake_get(url, timeout=15, data=None, headers=None):
        body = data.decode()
        calls.append(body)
        return _fake_page([{"secCode": "600031", "secName": "三一", "announcementTitle": "t1",
                            "announcementTime": 1798700000000, "adjunctUrl": "a.PDF",
                            "announcementId": "1"}])

    old_get = A._get
    A._get = fake_get
    try:
        A._ann_query("600031,", "sse", "2025-01-01", "2026-12-31", 2, page_size=50)
        assert "pageSize=30" in calls[0] and "pageNum=2" in calls[0], calls
        return {"page_size_forced_30": True}
    finally:
        A._get = old_get


def test_paging_union_and_limit_semantics():
    pages = {
        1: [{"announcementId": str(i), "announcementTitle": f"t{i}", "announcementTime": 1798700000000,
             "secCode": "600031", "secName": "三一", "adjunctUrl": "x.PDF"} for i in range(1, 31)],
        2: [{"announcementId": str(i), "announcementTitle": f"t{i}", "announcementTime": 1798700000000,
             "secCode": "600031", "secName": "三一", "adjunctUrl": "x.PDF"} for i in range(31, 61)],
        3: [{"announcementId": str(i), "announcementTitle": f"t{i}", "announcementTime": 1798700000000,
             "secCode": "600031", "secName": "三一", "adjunctUrl": "x.PDF"} for i in range(61, 71)],
    }
    seen_pages = []

    def fake_get(url, timeout=15, data=None, headers=None):
        body = data.decode()
        pn = int(body.split("pageNum=")[1].split("&")[0])
        seen_pages.append(pn)
        rows = pages.get(pn) or []
        return _fake_page(rows, total=70, has_more=pn < 3)

    old_get, old_sl = A._get, A._stock_list
    A._get = fake_get
    A._stock_list = lambda: [{"code": "600031", "orgId": "org600031"}]
    try:
        r = A.fetch_announcements_full("600031", "SH", "2025-01-01", "2026-12-31", limit=100)
        assert len(r["rows"]) == 70, len(r["rows"])
        assert len({x["id"] for x in r["rows"]}) == 70
        assert r["total"] == 70 and r["truncated"] is False and r["pages"] == 3, r
        assert seen_pages == [1, 2, 3], seen_pages
        # limit = 最多多少条 → 45 条需翻 2 页且标 truncated
        seen_pages.clear()
        r2 = A.fetch_announcements_full("600031", "SH", "2025-01-01", "2026-12-31", limit=45)
        assert len(r2["rows"]) == 45 and r2["truncated"] is True and r2["has_more"] is True, r2
        assert seen_pages == [1, 2], seen_pages
        # 兼容旧函数：返回列表
        assert len(A.fetch_announcements("600031", "SH", "2025-01-01", "2026-12-31", 10)) == 10
        return {"paging": True, "rows": 70, "limit45": 45}
    finally:
        A._get = old_get
        A._stock_list = old_sl


def test_paging_stops_when_repeating():
    same = [{"announcementId": str(i), "announcementTitle": "t", "announcementTime": 1798700000000,
             "secCode": "600031", "secName": "x", "adjunctUrl": "x.PDF"} for i in range(1, 31)]
    calls = []

    def fake_get(url, timeout=15, data=None, headers=None):
        calls.append(1)
        return _fake_page(same, total=999, has_more=True)   # 服务端忽略 pageNum 的形态

    old_get, old_sl = A._get, A._stock_list
    A._get = fake_get
    A._stock_list = lambda: [{"code": "600031", "orgId": "org600031"}]
    try:
        r = A.fetch_announcements_full("600031", "SH", "2025-01-01", "2026-12-31", limit=500)
        assert len(calls) == 2, calls          # 第二页无新 id → 立刻停
        assert len(r["rows"]) == 30, len(r["rows"])
        return {"stopped_on_repeat": True, "calls": len(calls)}
    finally:
        A._get = old_get
        A._stock_list = old_sl


def test_endpoint_v2_cache_key_and_shape():
    td = tempfile.mkdtemp(prefix="ann-endpoint-")
    old_cache = A.CACHE
    old_get, old_sl = A._get, A._stock_list
    rows = [{"announcementId": str(i), "announcementTitle": "t", "announcementTime": 1798700000000,
             "secCode": "600031", "secName": "x", "adjunctUrl": "x.PDF"} for i in range(1, 31)]

    def fake_get(url, timeout=15, data=None, headers=None):
        return _fake_page(rows, total=31, has_more=False)

    A.CACHE = td
    A._get = fake_get
    A._stock_list = lambda: [{"code": "600031", "orgId": "org600031"}]
    try:
        payload = A.fetch_announcements_payload("600031", "SH", "2025-01-01", "2026-12-31", 50)
        assert len(payload["rows"]) == 30 and payload["total"] == 31 and payload["page_size"] == 30
        d = A._cached("announcements", "600031", "2025-01-01_2026-12-31_l50_v2",
                      fetch=lambda: A.fetch_announcements_payload("600031", "SH", "2025-01-01",
                                                                  "2026-12-31", 50))
        assert isinstance(d["data"], dict) and len(d["data"]["rows"]) == 30
        assert os.path.exists(os.path.join(td, "announcements-600031-2025-01-01_2026-12-31_l50_v2.json"))
        return {"v2_cache_key": True, "shape_ok": True}
    finally:
        A.CACHE = old_cache
        A._get = old_get
        A._stock_list = old_sl
        import shutil
        shutil.rmtree(td, ignore_errors=True)


def test_actions_announcements_default_limit():
    import arena_actions as ca
    got = {}

    def fake_http_json(url, timeout=30):
        got["url"] = url
        got["timeout"] = timeout
        return {"ok": True, "data": [{"time": "2026-12-31", "title": "x"}],
                "total": 500, "truncated": True}

    old = ca._http_json
    ca._http_json = fake_http_json
    try:
        out = ca._announcements("sh600031", "2025-11-01", "2026-12-31")
        assert "limit=400" in got["url"], got
        assert out == [("2026-12-31", "x")], out
        assert ca._ANN_LAST.get("truncated") is True, ca._ANN_LAST
        return {"default_limit_400": True, "ann_last": ca._ANN_LAST}
    finally:
        ca._http_json = old


def test_health_build_id_and_ann_paging():
    """/health 带 build（进程内 sha12+mtime+pid+imported_at+磁盘 sha12）与 ann_paging 参数。

    a1de mail#3610 补充3(b)：build 原来每次请求现读磁盘 → 只证明「文件已改」不证明「进程已重启」。
    现在 sha256_12/mtime 是 import 时快照（进程真正在跑的代码），disk_sha256_12 才是磁盘现状。
    """
    b = A._build_id()
    assert isinstance(b, dict) and len(b.get("sha256_12") or "") == 12, b
    assert A.ANN_PAGE_SIZE == 30 and A.ANN_MAX_PAGES >= 100
    hb = A._health_build()
    assert hb["sha256_12"] == b["sha256_12"] and hb["disk_sha256_12"] == b["sha256_12"], hb
    assert isinstance(hb["pid"], int) and hb["imported_at"], hb
    hp = A._health_payload()
    assert hp["build"] == hb and hp["ann_paging"]["cache_key"] == "v2", hp["ann_paging"]
    src = (BASE / "data_plane" / "arena_data.py").read_text(encoding="utf-8")
    assert '"build": _health_build()' in src and '"ann_paging"' in src
    assert '"legacy_cache"] = True' in src
    return {"build": hb, "ann_paging_declared": True}


def test_module_base_not_src():
    """直接 import arena_actions（不经 get_ca）时三处路径默认也不在 src/ 下（除 CORRECTIONS_FILE 约定在 <BASE>/src）。"""
    import arena_actions as ca
    b = os.path.abspath(ca._BASE0)
    assert ca.CACHE_DIR == os.path.join(b, "cache", "actions"), ca.CACHE_DIR
    assert ca.TENCENT_QFQ_SNAP_DIR == os.path.join(b, "cache", "tencent_qfq"), ca.TENCENT_QFQ_SNAP_DIR
    assert ca.CORRECTIONS_FILE == os.path.join(b, "src", "corporate_action_corrections.json")
    assert not ca.TENCENT_QFQ_SNAP_DIR.startswith(os.path.join(b, "src")), ca.TENCENT_QFQ_SNAP_DIR
    return {"base": b, "paths": [ca.CACHE_DIR, ca.TENCENT_QFQ_SNAP_DIR, ca.CORRECTIONS_FILE]}


if __name__ == "__main__":
    res = {"module_base_not_src": test_module_base_not_src(),
           "health_build_id_and_ann_paging": test_health_build_id_and_ann_paging(),
           "page_size_fixed_30": test_page_size_fixed_30(),
           "paging_union_and_limit": test_paging_union_and_limit_semantics(),
           "paging_stops_on_repeat": test_paging_stops_when_repeating(),
           "endpoint_v2_cache_key": test_endpoint_v2_cache_key_and_shape(),
           "actions_announcements_default_limit": test_actions_announcements_default_limit()}
    print(json.dumps({"ok": True, "case": "announcements_paging", "result": res}, ensure_ascii=False))
