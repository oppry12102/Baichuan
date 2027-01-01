#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按日快照「200 + 完整数据 ≠ 数据属于请求的那一天」防护回归（e62e mail#3602 → 司衡 2027-01-01）。

背景：港交所 mutualmarket.aspx 对休市日静默返回上一有效日整表并把日期字段写成请求日。
本平台同类面：data_plane /universe（东财 RPT_VALUEANALYSIS_DET 按 TRADE_DATE 过滤）与
market.universe_asof 的回退路径。修法三层：
  1. data_plane.fetch_universe：落盘前校验每行 TRADE_DATE 都等于请求日，不等/缺失即报错（不缓存错日数据）；
  2. market.universe_asof 回退：只认 {ok, data:{date, rows}} 且 date == asof，否则回 []；
     （旧实现的 `j.get("universe") or j.get("rows") or j.get("data")` 对真实响应永远取不到 list）
  3. core.settle：u 为空 → 抛错拒绝结算（phase=error，调度器下轮重试），绝不「只拿指数结算」= 无声清仓。

断言（全部打桩/临时目录，不联网、不写生产）：
  A. fetch_universe 行内日期全等 → 正常返回；含别日 → RuntimeError；缺 TRADE_DATE → RuntimeError；
  B. universe_asof 回退：date 相符 → 解析出 sh/sz 符号；date 不符 / 顶层 rows 旧形状 / 报错 → []；
     membership.json 有 ≤asof 快照时根本不走回退；
  C. core.settle 在空宇宙上返回 ok=False、status.phase=error、错误串含「空宇宙」，且零账本写入；
  D. 生产 cache/membership.json 与 data_plane 现有 universe 缓存只读核对（形状与 date 一致）。
  E. 整表相同守卫（建议 b）：行内日期全对但与缓存里更早一份同 top 快照逐行 (代码,收盘,总市值) 全等
     → 报错不缓存（上游「静默结转 + 日期写成请求日」的特征）；rows<100 的小 top 不判；与更早快照
     只要有一行不同就放行。字符串行（"600000"）在 universe_asof 回退里解析成 sh600000。
"""
import json
import os
import sys
import tempfile
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "src"))
sys.path.insert(0, str(BASE / "data_plane"))

import importlib.util  # noqa: E402

spec = importlib.util.spec_from_file_location("arena_data_uni", BASE / "data_plane" / "arena_data.py")
A = importlib.util.module_from_spec(spec)
spec.loader.exec_module(A)

import common as C  # noqa: E402
import core as K    # noqa: E402
import market as M  # noqa: E402


def _row(code, date, mkt="SH"):
    return {"SECURITY_CODE": code, "SECUCODE": f"{code}.{mkt}", "SECURITY_NAME_ABBR": "x",
            "TOTAL_MARKET_CAP": 1.0, "CLOSE_PRICE": 1.0, "TRADE_DATE": date}


def case_a_fetch_universe_date_check():
    out = {}
    old = A._get

    def _mk(rows):
        return lambda url, timeout=15, data=None, headers=None: {"result": {"data": rows}}

    try:
        A._get = _mk([_row("600000", "2026-12-31 00:00:00"), _row("600036", "2026-12-31 00:00:00")])
        r = A.fetch_universe("2026-12-31", top=5)
        assert r["date"] == "2026-12-31" and r["count"] == 2, r
        out["ok_rows"] = r["count"]

        A._get = _mk([_row("600000", "2026-12-31 00:00:00"), _row("600036", "2026-12-30 00:00:00")])
        try:
            A.fetch_universe("2026-12-31", top=5)
            raise AssertionError("别日数据竟被接受")
        except RuntimeError as e:
            assert "date mismatch" in str(e), e
            out["wrong_date_rejected"] = str(e)[:80]

        bad = _row("600000", "2026-12-31 00:00:00")
        bad.pop("TRADE_DATE")
        A._get = _mk([bad])
        try:
            A.fetch_universe("2026-12-31", top=5)
            raise AssertionError("缺 TRADE_DATE 竟被接受")
        except RuntimeError as e:
            assert "date mismatch" in str(e), e
            out["missing_date_rejected"] = True

        A._get = _mk([])
        try:
            A.fetch_universe("2027-01-01", top=5)
            raise AssertionError("休市日空结果竟被接受")
        except RuntimeError as e:
            assert "no universe rows" in str(e), e
            out["holiday_empty_raises"] = True
    finally:
        A._get = old
    return out


def case_b_universe_asof_fallback():
    out = {}
    prod = C.BASE
    td = tempfile.mkdtemp(prefix="uni-fallback-")
    os.makedirs(os.path.join(td, "cache"), exist_ok=True)
    old_urlopen = urllib.request.urlopen
    old_cfg = C.load_config
    cfg = C.load_config()
    cfg["data"] = dict(cfg["data"], arena_data_url="http://127.0.0.1:9")
    cfg["universe"] = dict(cfg.get("universe") or {}, membership_min_rows=2)

    class _Resp:
        def __init__(self, obj):
            self._b = json.dumps(obj).encode()

        def read(self):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _with(obj, fn):
        urllib.request.urlopen = lambda url, timeout=15: _Resp(obj)
        return fn()

    try:
        C.BASE = td
        C.load_config = lambda: cfg
        # membership.json 不存在 → 走回退
        # a1de mail#3920 F3：主/回退都过质量闸（membership_min_rows，测试 cfg 调成 2 便于小样本）
        good = {"ok": True, "data": {"date": "2026-12-31", "count": 3,
                                     "rows": [_row("600000", "2026-12-31"),
                                              _row("000001", "2026-12-31", "SZ"),
                                              "600519"]}}
        u = _with(good, lambda: M.universe_asof("2026-12-31", cfg))
        assert u == ["sh600000", "sh600519", "sz000001"], u
        out["good"] = u

        # F4-R1：任一行解析不了 → 整表作废（旧代码 continue 静默丢行 = 部分宇宙）
        partial = {"ok": True, "data": {"date": "2026-12-31", "count": 3,
                                        "rows": [_row("600000", "2026-12-31"),
                                                 _row("000001", "2026-12-31", "SZ"),
                                                 {"TODO": "no code"}]}}
        assert _with(partial, lambda: M.universe_asof("2026-12-31", cfg)) == []
        out["partial_rows_rejected"] = True

        # F2-R4b：数据面回 stale 旧表（stale=true）→ 不认
        stale = {"ok": True, "stale": True, "stale_reason": "RuntimeError: identical",
                 "data": {"date": "2026-12-31", "count": 3,
                          "rows": [_row("600000", "2026-12-31"), _row("000001", "2026-12-31", "SZ")]}}
        assert _with(stale, lambda: M.universe_asof("2026-12-31", cfg)) == []
        out["stale_payload_rejected"] = True

        # F3：回退拿到少于 membership_min_rows 行 → 空（不拿小样本当宇宙）
        tiny = {"ok": True, "data": {"date": "2026-12-31", "count": 1,
                                     "rows": [_row("600000", "2026-12-31")]}}
        assert _with(tiny, lambda: M.universe_asof("2026-12-31", cfg)) == []
        out["tiny_fallback_rejected"] = True

        wrong = {"ok": True, "data": {"date": "2026-12-30", "count": 1, "rows": [_row("600000", "2026-12-30")]}}
        assert _with(wrong, lambda: M.universe_asof("2026-12-31", cfg)) == []
        out["date_mismatch_empty"] = True

        legacy = {"ok": True, "rows": [_row("600000", "2026-12-31")]}      # 顶层 rows，无日期可验
        assert _with(legacy, lambda: M.universe_asof("2026-12-31", cfg)) == []
        out["legacy_shape_rejected"] = True

        err = {"ok": False, "error": "RuntimeError: no universe rows"}
        assert _with(err, lambda: M.universe_asof("2027-01-01", cfg)) == []
        out["error_payload_empty"] = True

        def _raise(url, timeout=15):
            raise OSError("connection refused")
        urllib.request.urlopen = _raise
        assert M.universe_asof("2027-01-01", cfg) == []
        out["transport_error_empty"] = True

        # membership.json 有 ≤asof 快照 → 不走回退（urlopen 打桩成抛错也能拿到名单）
        # a1de mail#3920 F3：生产 108 期全 200 只；这里 membership_min_rows=2 下 2 只仍算合格快照。
        C.atomic_write_json(os.path.join(td, "cache", "membership.json"),
                            {"2026-11-30": ["sh600000", "sz000001"], "2026-12-31": ["sh600519"]})
        # 12-31 那期只有 1 只 → 过不了闸（< 2）→ 视同缺失 → 回退（urlopen 已打桩抛错）→ []
        assert M.universe_asof("2026-12-31", cfg) == []
        assert M.universe_asof("2026-12-15", cfg) == ["sh600000", "sz000001"]
        assert M.universe_asof("2026-10-01", cfg) == []          # 早于最早快照 → 回退 → 报错 → []
        # 值不是 list（字符串）→ 旧代码迭代字符得到 4 个「符号」；现在整期作废
        C.atomic_write_json(os.path.join(td, "cache", "membership.json"),
                            {"2026-12-31": "sh600000"})
        assert M.universe_asof("2026-12-31", cfg) == []
        out["membership_string_value_rejected"] = True
        # 混进坏符号 → 整期作废
        C.atomic_write_json(os.path.join(td, "cache", "membership.json"),
                            {"2026-12-31": ["sh600000", "sz000001", "BAD", "x"]})
        assert M.universe_asof("2026-12-31", cfg) == []
        out["membership_bad_symbol_rejected"] = True
        out["membership_preferred"] = True
    finally:
        urllib.request.urlopen = old_urlopen
        C.load_config = old_cfg
        C.BASE = prod
        import shutil
        shutil.rmtree(td, ignore_errors=True)
    return out


def case_c_settle_refuses_empty_universe():
    prod = C.BASE
    td = tempfile.mkdtemp(prefix="settle-empty-uni-")
    os.makedirs(os.path.join(td, "state"), exist_ok=True)
    old = (K.STATE_DIR, K.LEDGERS_DIR, K.REGISTRY_P, K.PERF_P, K.MCURVE_P, K.WEIGHTS_P,
           K.STATUS_P, K.LOCK_P, K.INTRADAY_STATUS_P, C.BASE)
    old_fns = (M.ensure_bars, M.load_local_bars, M.universe_asof)
    try:
        C.BASE = td
        K.STATE_DIR = os.path.join(td, "state")
        K.LEDGERS_DIR = os.path.join(K.STATE_DIR, "ledgers")
        K.REGISTRY_P = os.path.join(K.STATE_DIR, "registry.json")
        K.PERF_P = os.path.join(K.STATE_DIR, "perf.json")
        K.MCURVE_P = os.path.join(K.STATE_DIR, "mother_curve.json")
        K.WEIGHTS_P = os.path.join(K.STATE_DIR, "weights.json")
        K.STATUS_P = os.path.join(K.STATE_DIR, "status.json")
        K.LOCK_P = os.path.join(K.STATE_DIR, ".settle.lock")
        K.INTRADAY_STATUS_P = os.path.join(K.STATE_DIR, "intraday_status.json")
        M.ensure_bars = lambda *a, **k: {}
        M.load_local_bars = lambda sym, use_mem=True: {"2026-12-31": {"ts": "2026-12-31", "close": 1.0}}
        M.universe_asof = lambda asof, cfg=None: []
        r = K.settle(asof="2026-12-31", force=False, allow_redecide=False, notify=False,
                     reason="empty_universe_probe")
        assert r.get("ok") is False and "空宇宙" in str(r.get("error")), r
        st = C.read_json(K.STATUS_P, {}) or {}
        assert st.get("phase") == "error" and "空宇宙" in str(st.get("error")), st
        assert not os.path.isdir(K.LEDGERS_DIR) or not os.listdir(K.LEDGERS_DIR), os.listdir(K.LEDGERS_DIR)
        return {"ok": False, "phase": st.get("phase"), "error": str(r.get("error"))[:90],
                "ledgers_written": 0}
    finally:
        M.ensure_bars, M.load_local_bars, M.universe_asof = old_fns
        (K.STATE_DIR, K.LEDGERS_DIR, K.REGISTRY_P, K.PERF_P, K.MCURVE_P, K.WEIGHTS_P,
         K.STATUS_P, K.LOCK_P, K.INTRADAY_STATUS_P, C.BASE) = old
        K.anchor_base(force=True)
        import shutil
        shutil.rmtree(td, ignore_errors=True)


def case_e_identical_table_guard():
    out = {}
    td = tempfile.mkdtemp(prefix="uni-ident-")
    old_cache, old_get = A.CACHE, A._get

    def _mk(rows):
        return lambda url, timeout=15, data=None, headers=None: {"result": {"data": rows}}

    def _rows(date, n=120, bump=0.0):
        return [{"SECURITY_CODE": "%06d" % (600000 + i), "SECUCODE": "%06d.SH" % (600000 + i),
                 "SECURITY_NAME_ABBR": "x", "TOTAL_MARKET_CAP": 1.0e10 - i * 1e6,
                 "CLOSE_PRICE": round(10.0 + i * 0.01 + bump, 4),
                 "TRADE_DATE": date + " 00:00:00"} for i in range(n)]

    try:
        A.CACHE = td

        def _seed(date, top, rows):
            """按端点的方式落一份缓存（_cached 才会写盘）。"""
            return A._cached("universe", "all", f"{date}_t{top}",
                             fetch=lambda: A.fetch_universe(date, top))

        # 先落一份 12-30 的有效快照
        A._get = _mk(_rows("2026-12-30"))
        assert _seed("2026-12-30", 200, None)["data"]["count"] == 120
        # 12-31：日期字段被写成请求日，但整表与 12-30 相同 → 必须报错
        A._get = _mk(_rows("2026-12-31"))
        try:
            A.fetch_universe("2026-12-31", top=200)
            raise AssertionError("整表相同的静默结转竟被接受")
        except RuntimeError as e:
            assert "identical to previous snapshot 2026-12-30" in str(e), e
            out["identical_rejected"] = str(e)[:90]
        # 报错时不落盘（_cached 无该键旧缓存 → 回 ok=False，不写文件）
        d = _seed("2026-12-31", 200, None)
        assert d.get("ok") is False and "identical" in str(d.get("error")), d
        assert not os.path.exists(os.path.join(td, "universe-all-2026-12-31_t200.json"))
        out["not_cached_on_reject"] = True
        # 只要有一行不同 → 放行
        A._get = _mk(_rows("2026-12-31", bump=0.01))
        r = A.fetch_universe("2026-12-31", top=200)
        assert r["count"] == 120 and r["date"] == "2026-12-31", r
        out["one_row_differs_accepted"] = True
        # 小 top（rows<100）不判
        A._get = _mk(_rows("2027-01-04", n=5))
        assert A.fetch_universe("2027-01-04", top=5)["count"] == 5
        out["small_top_not_guarded"] = True
        # a1de mail#3920 F4-R2：跨 top 也要判（旧代码只比同 top → t300→t1000 漏判）。
        # 表按市值降序，t300 应是 t1000[:300] → 与任意更早快照的「重叠前缀」全等即判静默结转。
        A._get = _mk(_rows("2027-01-05"))
        try:
            A.fetch_universe("2027-01-05", top=300)
            raise AssertionError("跨 top 整表相同（12-30 t200 的前缀）竟被接受")
        except RuntimeError as e:
            assert "identical to previous snapshot 2026-12-30" in str(e), e
        out["other_top_identical_rejected"] = True
        # 换 top 但表变了 → 放行
        A._get = _mk(_rows("2027-01-05", bump=0.02))
        assert A.fetch_universe("2027-01-05", top=300)["count"] == 120
        out["other_top_differs_accepted"] = True
        # top 不是 500 的整数倍时，rows 会多于 top（页大小 500）——守卫比较的必须是切片后的 rows。
        # a1de mail#3920 F4-R2 之后：跨 top 也判 → 01-06 的 120 行与 12-30 的前 120 行全等 → 拒
        A._get = _mk(_rows("2027-01-06"))
        try:
            A.fetch_universe("2027-01-06", top=120)
            raise AssertionError("跨 top 前缀整表相同竟被接受")
        except RuntimeError as e:
            assert "identical to previous snapshot 2026-12-30" in str(e), e
        out["sliced_rows_compared"] = True
        # 01-07 表变了 → 放行并落盘；01-08 与 01-07 同表 → 拒（同 top 整表相同）
        A._get = _mk(_rows("2027-01-07", bump=0.03))
        assert A.fetch_universe("2027-01-07", top=120)["count"] == 120
        _seed("2027-01-07", 120, None)
        A._get = _mk(_rows("2027-01-08", bump=0.03))
        try:
            A.fetch_universe("2027-01-08", top=120)
            raise AssertionError("切片后整表相同竟被接受")
        except RuntimeError as e:
            assert "identical to previous snapshot 2027-01-07" in str(e), e
        out["same_top_after_slice_rejected"] = True
    finally:
        A.CACHE, A._get = old_cache, old_get
        import shutil
        shutil.rmtree(td, ignore_errors=True)
    return out


def case_d_prod_readonly():
    out = {}
    m = C.read_json(os.path.join(BASE, "cache", "membership.json"), {}) or {}
    ks = sorted(m)
    out["membership_snapshots"] = len(ks)
    out["membership_last"] = ks[-1] if ks else None
    out["membership_last_n"] = len(m[ks[-1]]) if ks else 0
    assert ks, "生产 membership.json 为空——空宇宙闸会挡住结算（需先修数据）"
    cdir = BASE / "data_plane" / "cache"
    n = 0
    for f in sorted(cdir.glob("universe-*.json")):
        d = json.load(open(f, encoding="utf-8"))
        dd = d.get("data") or {}
        assert isinstance(dd, dict) and dd.get("date"), (f.name, type(dd))
        assert str(f.name).startswith(f"universe-all-{dd['date']}_t"), (f.name, dd.get("date"))
        n += 1
    out["universe_cache_files_date_consistent"] = n
    # 生产缓存相邻交易日快照不得整表相同（守卫若在生产误报，结算会被挡）
    by_top = {}
    for f in sorted(cdir.glob("universe-*.json")):
        d = json.load(open(f, encoding="utf-8"))
        dd = d.get("data") or {}
        if len(dd.get("rows") or []) >= 100:
            by_top.setdefault(f.name.rsplit("_t", 1)[-1], []).append(
                (dd["date"], A._universe_key_rows(dd["rows"])))
    for top, items in by_top.items():
        items.sort()
        for (d0, k0), (d1, k1) in zip(items, items[1:]):
            assert k0 != k1, (top, d0, d1)
    out["prod_adjacent_snapshots_differ"] = {k: len(v) for k, v in by_top.items()}
    return out


def main():
    res = {"a_fetch_universe_date_check": case_a_fetch_universe_date_check(),
           "b_universe_asof_fallback": case_b_universe_asof_fallback(),
           "c_settle_refuses_empty_universe": case_c_settle_refuses_empty_universe(),
           "e_identical_table_guard": case_e_identical_table_guard(),
           "d_prod_readonly": case_d_prod_readonly()}
    print(json.dumps({"ok": True, "case": "universe_date_guard", "network_access": False,
                      "production_ledger_written": False, "result": res}, ensure_ascii=False))


if __name__ == "__main__":
    main()
