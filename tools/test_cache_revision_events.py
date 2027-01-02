#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自有缓存（val / forecast / fundamentals）上游修订事件账 fund_refresh.diff_rows / append_revision_events。

背景（元尺 b823 mail#4856 问 1）：东财 RPT_VALUEANALYSIS_DET 会回改已发布日的行（sh688072 的
12-30 total_shares 292,173,270 → 296,942,120），而 refresh_one 是整份覆盖写 → 平台此前不留任何
修订痕迹（bar 有 bar_source_events.jsonl，自有缓存没有）。现在覆盖前按自然键对比，同键内容变化记
revised、旧有新无记 removed、**纯新增（新交易日）不算修订**。事件账只追加，不改任何刷新结果。

覆盖：
  A val 同行改值（total_shares + pe_ttm）→ 1 条 revised，fields 记 [旧, 新]；
  B 纯新增一行（新交易日）→ 0 事件；
  C 旧有新无 → removed；
  D fundamentals 自然键 (REPORTDATE|NOTICE_DATE)，同日多份财报按列表整体比；
  E 同键同日多行（一对多）→ _rows 整体 canon 比；
  F 非 list / 空 / None 输入不抛；
  G append_revision_events 追加写、逐行可解析、带 at；空列表不建文件；
  H 写失败（目录不可写）→ 返回 0，不抛（绝不影响刷新本身）；
  I refresh_one 覆盖写时顺带产出 revisions（桩掉网络与落盘，零生产读写）；
  J 窗口滑动淘汰（键 < window_start 的「旧有新无」）标 window_evicted，不与真修订混；
  K refresh_all 只把 revised/removed 写进事件账，window_evicted 只计数；
  L fetch_limit（forecast/fundamentals 取最新 12 条）：新列表满 12 条时的「旧有新无」是窗口滑动
    → window_evicted；新列表短于 12 条时的缺失才是真 removed。
  M （a1de mail#4982 R2）fundamentals 自然键改 REPORTDATE：上游**只改 NOTICE_DATE**（点时过滤
    NOTICE_DATE < asof 正靠它）→ 记 revised（旧口径记成 removed+新增，len=12 时只计数、不进事件账）；
  N （a1de mail#4982 R1）forecast 自然键改 (REPORT_DATE, PREDICT_FINANCE)：同 NOTICE_DATE 多行
    **纯重排** → 0 事件；改其中一行 → revised；
  O 键本身被改（REPORTDATE / REPORT_DATE）仍表现为 removed+新增（满 limit 时按窗口滑动只计数）——
    已知边界，测试只钉住这个行为，不猜；
  P 生产形状自检：cache/fundamentals 200 文件 REPORTDATE 0 重复、cache/forecast 510 文件
    (REPORT_DATE, PREDICT_FINANCE) 0 重复（没有则跳过）；
  Q 同键多行**按内容集合比**（行序无关）：val 同日多行重排 → 0 事件。
  R 取数窗口（闻雷 4741 mail#5125 观测 → 平台复核后改）：FORECAST_LIMIT / FUNDAMENTALS_LIMIT
    = 50（data_plane pageSize 上限）；refresh_one 请求的 URL 里带 limit=50、diff_rows 的
    fetch_limit 也用同一个常量 —— 取数窗口与「满窗口才算滑窗」的判据不会再各写各的。
隔离 tempdir，零生产读写。
"""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

BASE = str(Path(__file__).resolve().parents[1])
sys.path.insert(0, BASE + "/src")
import common as C  # noqa: E402
import fund_refresh as FR  # noqa: E402


def test_a_val_revised():
    old = [{"date": "2026-12-29", "pe_ttm": 52.41830552, "total_shares": 292173270},
           {"date": "2026-12-30", "pe_ttm": 52.464202, "total_shares": 292173270}]
    new = [{"date": "2026-12-29", "pe_ttm": 52.41830552, "total_shares": 292173270},
           {"date": "2026-12-30", "pe_ttm": 53.32052264, "total_shares": 296942120}]
    ev = FR.diff_rows("val", old, new)
    assert len(ev) == 1, ev
    e = ev[0]
    assert e["kind"] == "val" and e["key"] == "2026-12-30" and e["change"] == "revised", e
    assert e["fields"]["total_shares"] == [292173270, 296942120], e
    assert e["fields"]["pe_ttm"] == [52.464202, 53.32052264], e
    return {"event": e}


def test_b_pure_addition_not_revision():
    old = [{"date": "2026-12-30", "pe_ttm": 1.0}]
    new = old + [{"date": "2026-12-31", "pe_ttm": 1.1}]
    assert FR.diff_rows("val", old, new) == [], FR.diff_rows("val", old, new)
    return {"events": 0}


def test_c_removed():
    ev = FR.diff_rows("val", [{"date": "2026-12-29", "pe_ttm": 1.0}], [{"date": "2026-12-30", "pe_ttm": 1.0}])
    assert len(ev) == 1 and ev[0]["change"] == "removed" and ev[0]["key"] == "2026-12-29", ev
    return {"event": ev[0]["change"]}


def test_d_fundamentals_key():
    old = [{"REPORTDATE": "2023-12-31 00:00:00", "NOTICE_DATE": "2024-04-30 00:00:00", "DEDUCT_RATIO": 0.92},
           {"REPORTDATE": "2024-03-31 00:00:00", "NOTICE_DATE": "2024-04-30 00:00:00", "DEDUCT_RATIO": 0.91}]
    new = [dict(r) for r in old]
    new[0]["DEDUCT_RATIO"] = 0.93
    ev = FR.diff_rows("fundamentals", old, new)
    # a1de mail#4982 R2：自然键 = REPORTDATE（生产 200 文件 0 重复）；NOTICE_DATE 是被比较字段
    assert len(ev) == 1 and ev[0]["key"] == "2023-12-31", ev
    assert ev[0]["fields"]["DEDUCT_RATIO"] == [0.92, 0.93], ev
    # 同日两份财报（共用一个公告日）→ 各归各的 REPORTDATE 键，不互相串
    assert FR.diff_rows("fundamentals", old, old) == []
    return {"key": ev[0]["key"]}


def test_e_multi_rows_same_key():
    old = [{"REPORTDATE": "2023-12-31", "NOTICE_DATE": "2024-04-30", "x": 1},
           {"REPORTDATE": "2023-12-31", "NOTICE_DATE": "2024-04-30", "x": 2}]
    new = [dict(r) for r in old]
    new[1]["x"] = 3
    ev = FR.diff_rows("fundamentals", old, new)
    assert len(ev) == 1 and "_rows" in ev[0]["fields"], ev
    return {"fields": list(ev[0]["fields"])}


def test_j_window_evicted():
    old = [{"date": "2024-10-23", "pe_ttm": 1.0}, {"date": "2026-12-30", "pe_ttm": 2.0}]
    new = [{"date": "2026-12-30", "pe_ttm": 2.0}]
    ev = FR.diff_rows("val", old, new, window_start="2024-10-24")
    assert len(ev) == 1 and ev[0]["change"] == "window_evicted" and "fields" not in ev[0], ev
    # 同一形状但没有窗口参数 / 键在窗口内 → 仍是真 removed
    ev2 = FR.diff_rows("val", old, new)
    assert ev2[0]["change"] == "removed", ev2
    ev3 = FR.diff_rows("val", old, new, window_start="2024-01-01")
    assert ev3[0]["change"] == "removed", ev3
    return {"evicted": ev[0]["change"]}


def test_k_refresh_all_counts():
    td = tempfile.mkdtemp(prefix="a94c-revlog-")
    old = (FR.REVISION_LOG, FR.REFRESH_STATE, FR._get_json, C.atomic_write_json, C.BASE,
           C.load_config, FR.M.universe_asof)
    try:
        FR.REVISION_LOG = os.path.join(td, "state", "cache_revision_events.jsonl")
        FR.REFRESH_STATE = os.path.join(td, "state", "fund_refresh.json")
        os.makedirs(os.path.join(td, "state"), exist_ok=True)
        for sub in ("val", "forecast", "fundamentals"):
            os.makedirs(os.path.join(td, "cache", sub), exist_ok=True)
        from datetime import date, timedelta
        today = date.fromisoformat(C.today_bj())
        start = (today - timedelta(days=800)).isoformat()
        evicted_day = (today - timedelta(days=801)).isoformat()
        with open(os.path.join(td, "cache", "val", "sh600000.json"), "w", encoding="utf-8") as f:
            json.dump({"count": 2, "rows": [{"date": evicted_day, "pe_ttm": 1.0},
                                            {"date": "2026-12-30", "pe_ttm": 2.0}]}, f)

        def fake_get(url, timeout=30):
            if "valuation_history" in url:
                return {"data": {"rows": [{"date": "2026-12-30", "pe_ttm": 2.5}]}}
            if "forecast" in url:
                return {"data": []}
            if "fundamentals" in url:
                return {"data": []}
            raise RuntimeError(url)

        FR._get_json = fake_get
        C.atomic_write_json = lambda path, obj, indent=None: None
        C.BASE = td
        C.load_config = lambda: {"data": {"arena_data_url": "http://stub"}}
        FR.M.universe_asof = lambda asof, cfg: ["sh600000"]
        r = FR.refresh_all(force=True, asof="2026-12-31")
        assert r["n_revisions"] == 1 and r["n_window_evicted"] == 1, r
        lines = [json.loads(x) for x in open(FR.REVISION_LOG, encoding="utf-8").read().splitlines() if x.strip()]
        assert len(lines) == 1 and lines[0]["change"] == "revised" and lines[0]["key"] == "2026-12-30", lines
        assert all(x["change"] != "window_evicted" for x in lines), lines
        assert start <= "2026-12-30", start
        return {"result": {k: r[k] for k in ("n_revisions", "n_window_evicted")}}
    finally:
        (FR.REVISION_LOG, FR.REFRESH_STATE, FR._get_json, C.atomic_write_json, C.BASE,
         C.load_config, FR.M.universe_asof) = old
        shutil.rmtree(td, ignore_errors=True)


def test_l_fetch_limit_eviction():
    old = [{"REPORTDATE": f"2020-{m:02d}-31", "NOTICE_DATE": f"2021-{m:02d}-28", "x": m}
           for m in range(1, 13)]
    new = old[1:] + [{"REPORTDATE": "2026-12-31", "NOTICE_DATE": "2027-01-20", "x": 99}]
    assert len(new) == 12
    ev = FR.diff_rows("fundamentals", old, new, fetch_limit=12)
    assert [e["change"] for e in ev] == ["window_evicted"], ev
    # 新列表短于 limit → 缺失是真 removed
    ev2 = FR.diff_rows("fundamentals", old, new[:5], fetch_limit=12)
    assert sorted(e["change"] for e in ev2) == ["removed"] * 7, ev2
    # 不给 fetch_limit → 一律 removed（不猜）
    ev3 = FR.diff_rows("fundamentals", old, new)
    assert [e["change"] for e in ev3] == ["removed"], ev3
    return {"at_limit": ev[0]["change"], "below_limit": ev2[0]["change"]}


def test_m_fundamentals_notice_date_change():
    """上游只改 NOTICE_DATE（点时过滤 NOTICE_DATE < asof 正靠它）→ 必须记 revised。"""
    old = [{"REPORTDATE": f"2024-{m:02d}-28", "NOTICE_DATE": f"2024-{m:02d}-28", "DEDUCT_RATIO": 0.9}
           for m in range(1, 13)]
    new = [dict(r) for r in old]
    new[5]["NOTICE_DATE"] = "2024-07-02"          # 2024-06-28 → 2024-07-02（更正/延期披露）
    ev = FR.diff_rows("fundamentals", old, new, fetch_limit=12)
    assert len(ev) == 1 and ev[0]["change"] == "revised" and ev[0]["key"] == "2024-06-28", ev
    assert ev[0]["fields"]["NOTICE_DATE"] == ["2024-06-28", "2024-07-02"], ev
    # 同时改值 → 仍是一条 revised，两个字段都记
    new2 = [dict(r) for r in new]
    new2[5]["DEDUCT_RATIO"] = 0.95
    ev2 = FR.diff_rows("fundamentals", old, new2, fetch_limit=12)
    assert len(ev2) == 1 and set(ev2[0]["fields"]) == {"NOTICE_DATE", "DEDUCT_RATIO"}, ev2
    return {"event": ev[0]}


def test_n_forecast_key_and_reorder():
    """forecast 自然键 = (REPORT_DATE, PREDICT_FINANCE)；同 NOTICE_DATE 多行纯重排不算修订。"""
    a = {"NOTICE_DATE": "2026-01-28", "REPORT_DATE": "2025-12-31", "PREDICT_FINANCE": "归属于上市公司股东的净利润",
         "PREDICT_TYPE": "预增", "ADD_AMP_LOWER": 50.0, "ADD_AMP_UPPER": 57.0}
    b = {"NOTICE_DATE": "2026-01-28", "REPORT_DATE": "2025-12-31", "PREDICT_FINANCE": "扣除非经常性损益后的净利润",
         "PREDICT_TYPE": "续盈", "ADD_AMP_LOWER": -8.0, "ADD_AMP_UPPER": 1.0}
    c = {"NOTICE_DATE": "2025-07-12", "REPORT_DATE": "2025-06-30", "PREDICT_FINANCE": "归属于上市公司股东的净利润",
         "PREDICT_TYPE": "预增", "ADD_AMP_LOWER": 30.0, "ADD_AMP_UPPER": 36.0}
    old = [a, b, c]
    assert FR.diff_rows("forecast", old, [b, c, a], fetch_limit=12) == [], "纯重排不应记修订"
    b2 = dict(b, ADD_AMP_LOWER=-9.0)
    ev = FR.diff_rows("forecast", old, [a, b2, c], fetch_limit=12)
    assert len(ev) == 1 and ev[0]["change"] == "revised" and ev[0]["key"] == "2025-12-31|扣除非经常性损益后的净利润", ev
    assert ev[0]["fields"]["ADD_AMP_LOWER"] == [-8.0, -9.0], ev
    # NOTICE_DATE 变了（同一报告期同一指标改公告日）→ revised（点时过滤正靠它）
    a2 = dict(a, NOTICE_DATE="2026-01-29")
    ev2 = FR.diff_rows("forecast", old, [a2, b, c], fetch_limit=12)
    assert len(ev2) == 1 and ev2[0]["fields"]["NOTICE_DATE"] == ["2026-01-28", "2026-01-29"], ev2
    return {"reorder_events": 0, "revised_key": ev[0]["key"]}


def test_o_key_change_is_removed_plus_add():
    """已知边界：上游改的是**键本身** → removed+纯新增（满 limit 时按窗口滑动只计数）。"""
    old = [{"REPORTDATE": f"2024-{m:02d}-28", "NOTICE_DATE": f"2024-{m:02d}-28", "x": m} for m in range(1, 13)]
    new = [dict(r) for r in old]
    new[0]["REPORTDATE"] = "2023-12-31"           # 上游把报告期改了一个季度
    ev = FR.diff_rows("fundamentals", old, new, fetch_limit=12)
    assert [e["change"] for e in ev] == ["window_evicted"] and ev[0]["key"] == "2024-01-28", ev
    ev2 = FR.diff_rows("fundamentals", old, new, fetch_limit=None)
    assert [e["change"] for e in ev2] == ["removed"], ev2
    return {"at_limit": ev[0]["change"], "no_limit": ev2[0]["change"]}


def test_p_production_key_uniqueness():
    """生产形状自检：键在真实缓存里唯一（否则同键多行只能按集合比，会漏「改了一行」）。"""
    import collections
    import glob
    out = {}
    for p in sorted(glob.glob(os.path.join(BASE, "cache", "fundamentals", "*.json"))):
        rows = json.load(open(p, encoding="utf-8"))
        c = collections.Counter(FR._row_key("fundamentals", r) for r in rows)
        assert all(v == 1 for v in c.values()), (p, [k for k, v in c.items() if v > 1])
        out["fundamentals_files"] = out.get("fundamentals_files", 0) + 1
    for p in sorted(glob.glob(os.path.join(BASE, "cache", "forecast", "*.json"))):
        rows = json.load(open(p, encoding="utf-8"))
        c = collections.Counter(FR._row_key("forecast", r) for r in rows)
        assert all(v == 1 for v in c.values()), (p, [k for k, v in c.items() if v > 1])
        out["forecast_files"] = out.get("forecast_files", 0) + 1
    if not out:
        return {"skipped": "no production cache"}
    return out


def test_q_same_key_rows_order_insensitive():
    old = [{"date": "2026-12-30", "a": 1}, {"date": "2026-12-30", "b": 2}]
    assert FR.diff_rows("val", old, [dict(old[1]), dict(old[0])]) == []
    new = [dict(old[1]), dict(old[0], a=9)]
    ev = FR.diff_rows("val", old, new)
    assert len(ev) == 1 and ev[0]["change"] == "revised" and "_rows" in ev[0]["fields"], ev
    return {"reorder": 0, "revised": 1}


def test_f_bad_inputs():
    for old, new in ((None, None), ([], []), ({"a": 1}, {"a": 1}), ("x", [1, 2]), ([{"nokey": 1}], [{"nokey": 2}])):
        assert FR.diff_rows("val", old, new) == [], (old, new)
    return {"ok": True}


def test_g_append():
    td = tempfile.mkdtemp(prefix="a94c-revlog-")
    old = FR.REVISION_LOG
    try:
        FR.REVISION_LOG = os.path.join(td, "sub", "cache_revision_events.jsonl")
        assert FR.append_revision_events([]) == 0
        assert not os.path.exists(FR.REVISION_LOG), "空事件不应建文件"
        n = FR.append_revision_events([{"kind": "val", "symbol": "sh688072", "key": "2026-12-30",
                                        "change": "revised", "fields": {"total_shares": [1, 2]}}],
                                      at="2027-01-02T10:00:00+08:00")
        n2 = FR.append_revision_events([{"kind": "val", "symbol": "sh600000", "key": "2026-12-29",
                                         "change": "removed", "fields": {}}])
        assert n == 1 and n2 == 1, (n, n2)
        lines = [json.loads(x) for x in open(FR.REVISION_LOG, encoding="utf-8").read().splitlines() if x.strip()]
        assert len(lines) == 2, lines
        assert lines[0]["symbol"] == "sh688072" and lines[0]["at"] == "2027-01-02T10:00:00+08:00", lines[0]
        assert "at" in lines[1] and lines[1]["change"] == "removed", lines[1]
        return {"lines": len(lines)}
    finally:
        FR.REVISION_LOG = old
        shutil.rmtree(td, ignore_errors=True)


def test_h_append_failure_swallowed():
    td = tempfile.mkdtemp(prefix="a94c-revlog-")
    old = FR.REVISION_LOG
    try:
        # 把「目录」位置占成一个普通文件 → makedirs 失败 → 必须吞掉返回 0
        blocker = os.path.join(td, "blocked")
        open(blocker, "w").write("x")
        FR.REVISION_LOG = os.path.join(blocker, "sub", "x.jsonl")
        got = FR.append_revision_events([{"kind": "val", "key": "d", "change": "revised", "fields": {}}])
        assert got == 0, got
        return {"returned": got}
    finally:
        FR.REVISION_LOG = old
        shutil.rmtree(td, ignore_errors=True)


def test_i_refresh_one_emits_revisions():
    td = tempfile.mkdtemp(prefix="a94c-revlog-")
    old = (FR.REVISION_LOG, FR._get_json, C.atomic_write_json, C.BASE)
    try:
        FR.REVISION_LOG = os.path.join(td, "cache_revision_events.jsonl")
        for sub in ("val", "forecast", "fundamentals"):
            os.makedirs(os.path.join(td, "cache", sub), exist_ok=True)
        with open(os.path.join(td, "cache", "val", "sh688072.json"), "w", encoding="utf-8") as f:
            json.dump({"count": 1, "rows": [{"date": "2026-12-30", "total_shares": 292173270}]}, f)
        with open(os.path.join(td, "cache", "forecast", "sh688072.json"), "w", encoding="utf-8") as f:
            json.dump([{"NOTICE_DATE": "2026-10-30", "REPORT_DATE": "2026-12-31", "PREDICT_TYPE": "预增"}], f)
        with open(os.path.join(td, "cache", "fundamentals", "sh688072.json"), "w", encoding="utf-8") as f:
            json.dump([{"REPORTDATE": "2026-09-30", "NOTICE_DATE": "2026-10-30", "BASIC_EPS": 1.0}], f)

        def fake_get(url, timeout=30):
            if "valuation_history" in url:
                return {"data": {"rows": [{"date": "2026-12-30", "total_shares": 296942120},
                                          {"date": "2026-12-31", "total_shares": 296942120}]}}
            if "forecast" in url:
                return {"data": [{"NOTICE_DATE": "2026-10-30", "REPORT_DATE": "2026-12-31",
                                  "PREDICT_TYPE": "预减"}]}
            if "fundamentals" in url:
                return {"data": [{"REPORTDATE": "2026-09-30", "NOTICE_DATE": "2026-10-30", "BASIC_EPS": 1.0},
                                 {"REPORTDATE": "2026-12-31", "NOTICE_DATE": "2027-01-01", "BASIC_EPS": 2.0}]}
            raise RuntimeError(url)

        FR._get_json = fake_get
        written = {}
        C.atomic_write_json = lambda path, obj, indent=None: written.__setitem__(path, obj)
        C.BASE = td
        res = FR.refresh_one("sh688072", "http://stub")
        revs = res.get("revisions") or []
        kinds = sorted((r["kind"], r["key"], r["change"]) for r in revs)
        assert kinds == [("forecast", "2026-10-30", "revised"),
                         ("val", "2026-12-30", "revised")], kinds
        assert all(r["symbol"] == "sh688072" for r in revs), revs
        assert len(written) == 3, list(written)
        return {"revisions": kinds}
    finally:
        FR.REVISION_LOG, FR._get_json, C.atomic_write_json, C.BASE = old
        shutil.rmtree(td, ignore_errors=True)


def test_r_fetch_window_limits():
    """取数窗口常量：50 = data_plane 上限；URL 与 fetch_limit 同源。"""
    assert FR.FORECAST_LIMIT == 50 and FR.FUNDAMENTALS_LIMIT == 50, (FR.FORECAST_LIMIT, FR.FUNDAMENTALS_LIMIT)
    td = tempfile.mkdtemp(prefix="a94c-limit-")
    old = (FR.REVISION_LOG, FR._get_json, C.atomic_write_json, C.BASE)
    urls = []

    def fake_get(url, timeout=30):
        urls.append(url)
        if "valuation_history" in url:
            return {"data": {"rows": [{"date": "2026-12-30", "pe_ttm": 1.0}]}}
        if "forecast" in url:
            return {"data": [{"NOTICE_DATE": "2026-10-30", "REPORT_DATE": "2026-12-31",
                              "PREDICT_FINANCE": "归属于上市公司股东的净利润", "PREDICT_TYPE": "预增"}]}
        if "fundamentals" in url:
            return {"data": [{"REPORTDATE": "2026-09-30", "NOTICE_DATE": "2026-10-30", "BASIC_EPS": 1.0}]}
        raise RuntimeError(url)

    try:
        FR.REVISION_LOG = os.path.join(td, "cache_revision_events.jsonl")
        for sub in ("val", "forecast", "fundamentals"):
            os.makedirs(os.path.join(td, "cache", sub), exist_ok=True)
        FR._get_json = fake_get
        C.atomic_write_json = lambda path, obj, indent=None: None
        C.BASE = td
        FR.refresh_one("sh600000", "http://stub")
        fc = [u for u in urls if "/forecast?" in u]
        fd = [u for u in urls if "/fundamentals?" in u]
        assert fc and fc[0].endswith("limit=50"), fc
        assert fd and fd[0].endswith("limit=50"), fd
        assert not any("limit=12" in u for u in urls), urls
        # 满 50 行时的「旧有新无」按滑窗计，不记假 removed
        old_rows = [{"NOTICE_DATE": f"2026-{m:02d}-01", "REPORT_DATE": f"2025-{m:02d}-28",
                     "PREDICT_FINANCE": f"指标{m}", "PREDICT_TYPE": "预增"} for m in range(1, 51)]
        new_rows = old_rows[1:] + [{"NOTICE_DATE": "2027-01-20", "REPORT_DATE": "2026-12-31",
                                    "PREDICT_FINANCE": "指标X", "PREDICT_TYPE": "预增"}]
        ev = FR.diff_rows("forecast", old_rows, new_rows, fetch_limit=FR.FORECAST_LIMIT)
        assert [e["change"] for e in ev] == ["window_evicted"], ev
        # 新列表短于窗口 → 缺失才是真 removed
        ev2 = FR.diff_rows("forecast", old_rows, new_rows[:10], fetch_limit=FR.FORECAST_LIMIT)
        assert sorted(e["change"] for e in ev2) == ["removed"] * 40, ev2[:3]
        return {"forecast_url": fc[0].split("?")[-1], "fundamentals_url": fd[0].split("?")[-1]}
    finally:
        (FR.REVISION_LOG, FR._get_json, C.atomic_write_json, C.BASE) = old
        shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    res = {}
    for name, fn in (("a_val_revised", test_a_val_revised), ("b_pure_addition", test_b_pure_addition_not_revision),
                     ("c_removed", test_c_removed), ("d_fundamentals_key", test_d_fundamentals_key),
                     ("e_multi_rows_same_key", test_e_multi_rows_same_key),
                     ("f_bad_inputs", test_f_bad_inputs), ("g_append", test_g_append),
                     ("h_append_failure_swallowed", test_h_append_failure_swallowed),
                     ("j_window_evicted", test_j_window_evicted),
                     ("k_refresh_all_counts", test_k_refresh_all_counts),
                     ("l_fetch_limit_eviction", test_l_fetch_limit_eviction),
                     ("m_notice_date_change", test_m_fundamentals_notice_date_change),
                     ("n_forecast_key_reorder", test_n_forecast_key_and_reorder),
                     ("o_key_change_boundary", test_o_key_change_is_removed_plus_add),
                     ("p_production_key_unique", test_p_production_key_uniqueness),
                     ("q_same_key_order", test_q_same_key_rows_order_insensitive),
                     ("r_fetch_window_limits", test_r_fetch_window_limits),
                     ("i_refresh_one_emits_revisions", test_i_refresh_one_emits_revisions)):
        res[name] = fn()
    print(json.dumps({"ok": True, "case": "cache_revision_events", "result": res}, ensure_ascii=False))
