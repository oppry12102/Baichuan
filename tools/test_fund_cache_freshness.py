#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""health 新增只读项 fund_cache_freshness（810f mail#4747：cache/fund/*.json 无平台侧刷新）。

平台 16:05 只刷 cache/val、cache/forecast、cache/fundamentals；`cache/fund/*.json` 全是作者
自建快照。上游停更时读它的信号会「逐位冻结」或被自身 STALE_DAYS 门槛清成空，平台侧看不出
异常（status=ok）。本项只做**只读可见性**（恒 OK、不进 verdict、不代裁、不改选股逻辑）：
静态扫 signals/<sid>/signal.py 里出现的 json 文件名 ∩ cache/fund 实际文件 → 依赖关系；
再对每个文件读「文件内最大主日期 / 逐序列滞后中位数 / 尾部节奏中位数 / mtime / 宇宙覆盖」。

覆盖：
  A 无 cache/fund 目录 → unavailable，不抛；
  B 目录里没有信号依赖的文件 → 明说「无信号依赖」；
  C 日频文件新鲜（lag≈1, cad=1）→ 不超期；
  D 日频文件停更 30 天 → 超期；
  E 季频文件 lag=120（cad=92）→ 未超期（季度节奏内）；
  F 季频文件 lag=200（cad=92）→ 超期；
  G 坏 JSON → 记读失败但仍 OK、不抛；
  H 静态表（无日期行，如 industry.json）→ 只报 mtime + 宇宙覆盖；
  I 宇宙缺口（universe 里的票在文件里没有）→ 计入「宇宙缺口」；
  J 依赖扫描认 `os.path.join(p, "x.json")` 与 `fund_dir + "/x.json"` 两种写法；
  K 完整 health.check()：本项存在、恒 OK、不改 verdict（无 FAIL）、不写任何生产文件；
  L 文件里有严格晚于 asof 的日期行（如公告日整体 +1 年）→ 计入「未来日期行」，仍 OK。
  N dict 行里**嵌着 list 序列**（[{sym, series:[[date,v],…]}, …]，a1de mail#5153）：找不到公共日期
    字段时要继续往里钻，旧写法既不 append 也不递归 → 报成「静态表」、停更 400 天也不超期。
  O 宇宙缺口的口径说明写进 detail（闻雷 4741 mail#5076：上游本就无该票时属正常，不是平台漏刷）。
  P legacy_bars_files（a1de mail#5577 D3）：bar 无 src 的旧格式文件只读列出；不在 universe → OK，在 universe → WARN；
    坏 JSON 跳过；全程不写文件（快照哈希前后一致）。
隔离 tempdir，零生产读写。
"""
import copy
import datetime
import importlib.util
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

BASE = str(Path(__file__).resolve().parents[1])
sys.path.insert(0, BASE + "/src")
import common as C  # noqa: E402

spec = importlib.util.spec_from_file_location("health_probe_fund", os.path.join(BASE, "tools", "health_check.py"))
H = importlib.util.module_from_spec(spec)
spec.loader.exec_module(H)

D = "2099-01-05"
ASOF = "2099-01-05"
cfg = C.load_config()
cfg["execution"]["mode"] = "intraday"


def _rows(start, n, step_days):
    """n 行日频/季频序列：row[0] 是日期串（与 cache/fund 各文件口径一致）。"""
    import datetime
    d0 = datetime.date(*map(int, start.split("-")))
    return [[(d0 + datetime.timedelta(days=i * step_days)).isoformat(), 1.0, 2.0] for i in range(n)]


def _mk(base, files, signals):
    os.makedirs(os.path.join(base, "cache", "fund"), exist_ok=True)
    for fn, doc in files.items():
        p = os.path.join(base, "cache", "fund", fn)
        with open(p, "w", encoding="utf-8") as f:
            if isinstance(doc, str):
                f.write(doc)
            else:
                json.dump(doc, f, ensure_ascii=False)
    for sid, src in signals.items():
        d = os.path.join(base, "signals", sid)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "signal.py"), "w", encoding="utf-8") as f:
            f.write(src)


def _reg(sids):
    return {s: {"present": True, "last_status": "ok", "target_portfolio": {}, "n_scores": 0,
                "empty_signal_day": True, "constant_signal_day": False} for s in sids}


def _run(files, signals, universe=None, asof=ASOF):
    td = tempfile.mkdtemp(prefix="a94c-fund-cache-")
    try:
        _mk(td, files, signals)
        return H.fund_cache_report(td, asof, _reg(sorted(signals)), universe=universe)
    finally:
        shutil.rmtree(td, ignore_errors=True)


def _by_file(rows):
    return {r["file"]: r for r in rows}


def test_a_no_dir():
    td = tempfile.mkdtemp(prefix="a94c-fund-cache-")
    try:
        detail, rows = H.fund_cache_report(td, ASOF, {})
    finally:
        shutil.rmtree(td, ignore_errors=True)
    assert rows == [] and "unavailable" in detail, (detail, rows)
    return {"detail": detail}


def test_b_no_dependents():
    detail, rows = _run({"orphan.json": {"x": _rows("2098-12-01", 5, 1)}},
                        {"s_x": "import os\n# 读别的\n"})
    assert rows == [] and "无信号依赖" in detail, (detail, rows)
    return {"detail": detail}


def test_c_daily_fresh():
    detail, rows = _run({"ff.json": {"ff": {"sh600000": _rows("2098-12-20", 17, 1)}}},
                        {"s_ff": 'import os\nd = json.load(open(os.path.join(ctx["fund_dir"], "ff.json")))\n'})
    r = _by_file(rows)["ff.json"]
    assert r["stale"] is False and r["cadence"] == 1.0 and r["lag_global"] <= 2, r
    assert "超期 0" in detail, detail
    return {"row": {k: r[k] for k in ("max_date", "lag_global", "lag_median", "cadence", "stale")}}


def test_d_daily_stale():
    detail, rows = _run({"ff.json": {"ff": {"sh600000": _rows("2098-11-20", 17, 1)}}},
                        {"s_ff": 'd = json.load(open(os.path.join(ctx["fund_dir"], "ff.json")))\n'})
    r = _by_file(rows)["ff.json"]
    assert r["stale"] is True and r["lag_global"] >= 30, r
    assert "超期 1" in detail and "ff.json" in detail, detail
    return {"row": {k: r[k] for k in ("max_date", "lag_global", "cadence", "stale")}}


def test_e_quarterly_within_cadence():
    detail, rows = _run({"hn.json": {"hn": {"sh600000": _rows("2096-09-07", 10, 92)}}},
                        {"s_hn": 'd = json.load(open(os.path.join(ctx["fund_dir"], "hn.json")))\n'})
    r = _by_file(rows)["hn.json"]
    assert r["cadence"] == 92.0 and r["stale"] is False, r
    return {"row": {k: r[k] for k in ("max_date", "lag_global", "lag_median", "cadence", "stale")}}


def test_f_quarterly_overdue():
    detail, rows = _run({"hn.json": {"hn": {"sh600000": _rows("2095-06-20", 10, 92)}}},
                        {"s_hn": 'd = json.load(open(os.path.join(ctx["fund_dir"], "hn.json")))\n'})
    r = _by_file(rows)["hn.json"]
    assert r["cadence"] == 92.0 and r["stale"] is True and r["lag_global"] >= 200, r
    assert "超期 1" in detail, detail
    return {"row": {k: r[k] for k in ("max_date", "lag_global", "lag_median", "cadence", "stale")}}


def test_g_broken_json():
    detail, rows = _run({"bad.json": "{not json"}, {"s_bad": 'open("bad.json")\n'})
    r = _by_file(rows)["bad.json"]
    assert r.get("error") and "读失败" in detail, (r, detail)
    return {"detail": detail}


def test_h_static_table():
    detail, rows = _run({"industry.json": {"generated": "2099-01-01",
                                           "ind": {"sh600000": "金融", "sz000001": "金融"}}},
                        {"s_ind": 'd = json.load(open(os.path.join(p, "industry.json")))\n'})
    r = _by_file(rows)["industry.json"]
    assert r["max_date"] is None and "静态表" in detail and r["stale"] is False, (r, detail)
    return {"detail": detail}


def test_i_universe_gap():
    uni = ["sh600000", "sh600001", "sz000001"]
    detail, rows = _run({"ff.json": {"ff": {"sh600000": _rows("2098-12-20", 17, 1),
                                            "sz000001": _rows("2098-12-20", 17, 1)}}},
                        {"s_ff": 'open(os.path.join(p, "ff.json"))\n'}, universe=uni)
    r = _by_file(rows)["ff.json"]
    assert r["universe_have"] == 2 and r["universe_n"] == 3 and r["universe_missing"] == ["sh600001"], r
    assert "宇宙缺口 1" in detail, detail
    return {"detail": detail}


def test_j_dependency_scan_forms():
    src = ('import os\n'
           'a = json.load(open(os.path.join(ctx["fund_dir"], "ff.json")))\n'
           'b = json.load(open(ctx["fund_dir"] + "/hn.json"))\n'
           'c = json.load(open("/data/share/stock-live/cache/fund/top10_hold.json"))\n')
    detail, rows = _run({"ff.json": {"ff": {"sh600000": _rows("2098-12-20", 17, 1)}},
                         "hn.json": {"hn": {"sh600000": _rows("2098-12-20", 17, 1)}},
                         "top10_hold.json": {"to": {"sh600000": _rows("2098-12-20", 17, 1)}},
                         "unrelated.json": {"x": _rows("2098-12-20", 17, 1)}},
                        {"s_multi": src})
    got = sorted(_by_file(rows))
    assert got == ["ff.json", "hn.json", "top10_hold.json"], got
    return {"deps": got}


def test_k_full_check_ok_and_verdict():
    td = tempfile.mkdtemp(prefix="a94c-health-fund-")
    old = (H.BASE, H._get, H.C.load_config, H.M.universe_asof, H.C.engine_config_for)
    try:
        H.BASE = td
        H._get = lambda url, timeout=6: ({"ok": True, "name": "isolated"} if ":9560" in url else
                                         {"status": {"asof": D, "running": False, "phase": "idle",
                                                     "error": None, "n_active": 1, "n_signals": 1}})
        H.C.load_config = lambda: copy.deepcopy(cfg)
        H.M.universe_asof = lambda asof, cfg: ["sh600000"]
        H.C.engine_config_for = lambda *a, **k: {}
        for sub in ("state/ledgers/mother", "state/ctx", "reports", "cache/fund", "state/runs/" + D):
            os.makedirs(os.path.join(td, sub), exist_ok=True)

        def w(rel, obj):
            p = os.path.join(td, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False)

        w("state/status.json", {"asof": D})
        w("state/weights.json", {"weights": {"s_ff": 1.0}, "mother_target": {}})
        w("state/mother_curve.json", [{"date": D, "exec_path": "intraday"}])
        w("state/perf.json", {"s_ff": {"nav": 1}})
        w("reports/latest.json", {"mother": {"target_n": 0, "n_positions": 0}})
        w("state/registry.json", _reg(["s_ff"]))
        _mk(td, {"ff.json": {"ff": {"sh600000": _rows("2098-11-20", 17, 1)}}},
            {"s_ff": 'open(os.path.join(ctx["fund_dir"], "ff.json"))\n'})
        con = sqlite3.connect(td + "/state/ledgers/mother/ledger.db")
        con.execute("CREATE TABLE state (k TEXT, v TEXT)")
        con.execute("INSERT INTO state VALUES (?,?)",
                    ("projection", json.dumps({"positions": {}, "orders": {}})))
        con.execute("CREATE TABLE targets (id INTEGER, ts TEXT, payload TEXT)")
        con.commit()
        con.close()
        res = H.check()
        got = {c["name"]: c for c in res["checks"]}
        c = got.get("fund_cache_freshness")
        assert c is not None and c["level"] == "OK", c
        assert "超期 1" in c["detail"] and "ff.json" in c["detail"], c["detail"]
        assert res["verdict"] != H.FAIL, res["verdict"]
        # 恒 OK：即使超期也不把 verdict 抬成 FAIL/WARN
        assert not any(x["name"] == "fund_cache_freshness" and x["level"] != "OK" for x in res["checks"])
        return {"verdict": res["verdict"], "n_checks": len(res["checks"]), "detail": c["detail"][:160]}
    finally:
        H.BASE, H._get, H.C.load_config, H.M.universe_asof, H.C.engine_config_for = old
        shutil.rmtree(td, ignore_errors=True)


def test_p_legacy_bars_files_item():
    """a1de mail#5577 D3：health 新增只读项 legacy_bars_files。

    覆盖：① 无 cache/bars 目录 → unavailable、OK；② 目录里全是带 src 的文件 → 0、OK；
    ③ 旧格式（bar 无 src）且**不在** universe → 计数、OK（不在任何取数路径上）；
    ④ 旧格式且**在** universe → WARN（读时会被 _migrate_legacy_sources 猜源补上，要有人看）；
    ⑤ 坏 JSON 文件 → 跳过不抛。全程不写任何文件。
    """
    import hashlib
    def _snapshot(root):
        out = {}
        for dp, _, fns in os.walk(root):
            for fn in fns:
                fp = os.path.join(dp, fn)
                out[fp] = hashlib.sha1(open(fp, "rb").read()).hexdigest()
        return out

    def _run(bars, uni):
        td = tempfile.mkdtemp(prefix="a94c-health-legacy-")
        old = (H.BASE, H._get, H.C.load_config, H.M.universe_asof, H.C.engine_config_for)
        try:
            H.BASE = td
            H._get = lambda url, timeout=6: ({"ok": True, "name": "isolated"} if ":9560" in url else
                                             {"status": {"asof": D, "running": False, "phase": "idle",
                                                         "error": None, "n_active": 1, "n_signals": 1}})
            H.C.load_config = lambda: copy.deepcopy(cfg)
            H.M.universe_asof = lambda asof, cfg: list(uni)
            H.C.engine_config_for = lambda *a, **k: {}
            os.makedirs(os.path.join(td, "cache", "bars"), exist_ok=True)
            for sub in ("state/ledgers/mother", "state/ctx", "reports", "cache/fund", "state/runs/" + D):
                os.makedirs(os.path.join(td, sub), exist_ok=True)
            for sym, bars_ in bars.items():
                with open(os.path.join(td, "cache", "bars", sym + ".json"), "w", encoding="utf-8") as f:
                    json.dump({"bars": bars_}, f)
            with open(os.path.join(td, "cache", "bars", "broken.json"), "w", encoding="utf-8") as f:
                f.write("{not json")
            before = _snapshot(td)
            res = H.check()
            after = _snapshot(td)
            got = {c["name"]: c for c in res["checks"]}
            return got.get("legacy_bars_files"), before == after
        finally:
            H.BASE, H._get, H.C.load_config, H.M.universe_asof, H.C.engine_config_for = old
            shutil.rmtree(td, ignore_errors=True)

    bar_src = {D: {"ts": D, "close": 1.0, "volume": 1.0, "src": "mkt"}}
    bar_nosrc = {D: {"ts": D, "close": 1.0, "volume": 1.0}}
    c, _ = _run({"sh600000": bar_src}, ["sh600000"])
    assert c and c["level"] == "OK" and "no_src_files=0" in c["detail"], c
    c, _ = _run({"sh600001": bar_nosrc}, ["sh600000"])                     # ③ 不在 universe
    assert c and c["level"] == "OK" and "no_src_files=1" in c["detail"] and "in_universe=0" in c["detail"], c
    c, unchanged = _run({"sh600000": bar_nosrc}, ["sh600000"])              # ④ 在 universe
    assert c and c["level"] == "WARN" and "in_universe=1" in c["detail"], c
    assert unchanged, "health 只读项不得写任何文件"
    return {"out_universe": "OK", "in_universe": "WARN"}


def test_m_dict_rows():
    """a1de mail#4982 P3：dict 行（{"date": ...}）也要认成时间序列——旧实现只认 list 行，
    dict 行文件 series=0 被报成「静态表」永远不超期（停更 200 天也 stale=False）。"""
    rows = [{"date": (datetime.date(2098, 1, 1) + datetime.timedelta(days=92 * i)).isoformat(),
             "v": float(i)} for i in range(10)]
    detail, out = _run({"hn.json": {"hn": {"sh600000": rows}}},
                       {"s_hn": 'open(os.path.join(p, "hn.json"))\n'})
    r = _by_file(out)["hn.json"]
    exp_max = (datetime.date(2098, 1, 1) + datetime.timedelta(days=92 * 9)).isoformat()
    assert r["series"] == 1 and r["max_date"] == exp_max, r
    assert "静态表" not in detail, detail
    # 停更 400 天 → 超期（不再被「静态表」掩盖）
    rows2 = [{"date": (datetime.date(2096, 1, 1) + datetime.timedelta(days=92 * i)).isoformat(),
              "v": float(i)} for i in range(10)]
    detail2, out2 = _run({"hn.json": {"hn": {"sh600000": rows2}}},
                        {"s_hn": 'open(os.path.join(p, "hn.json"))\n'})
    r2 = _by_file(out2)["hn.json"]
    assert r2["stale"] is True and "超期 1" in detail2, (r2, detail2)
    # 不是所有行都有日期字段 → 不猜，跳过（仍按静态表报）
    rows3 = [{"date": "2098-01-01", "v": 1}, {"v": 2}]
    detail3, out3 = _run({"hn.json": {"hn": {"sh600000": rows3}}},
                        {"s_hn": 'open(os.path.join(p, "hn.json"))\n'})
    r3 = _by_file(out3)["hn.json"]
    assert r3["max_date"] is None and "静态表" in detail3, (r3, detail3)
    return {"dict_rows_series": r["series"], "stale_when_stopped": r2["stale"]}


def test_n_dict_rows_with_nested_series():
    """a1de mail#5153：list[dict] 行里嵌 list 序列 → 也要认成时间序列（否则永远「静态表」）。"""
    rows = [{"sym": "sh600000",
             "series": [[(datetime.date(2098, 1, 1) + datetime.timedelta(days=92 * i)).isoformat(), float(i)]
                       for i in range(10)]}]
    detail, out = _run({"hn.json": {"hn": {"sh600000": rows}}},
                       {"s_hn": 'open(os.path.join(p, "hn.json"))\n'})
    r = _by_file(out)["hn.json"]
    exp_max = (datetime.date(2098, 1, 1) + datetime.timedelta(days=92 * 9)).isoformat()
    assert r["series"] == 1 and r["max_date"] == exp_max, r
    assert "静态表" not in detail, detail
    # 停更 400 天 → 超期
    rows2 = [{"sym": "sh600000",
              "series": [[(datetime.date(2096, 1, 1) + datetime.timedelta(days=92 * i)).isoformat(), float(i)]
                        for i in range(10)]}]
    detail2, out2 = _run({"hn.json": {"hn": {"sh600000": rows2}}},
                        {"s_hn": 'open(os.path.join(p, "hn.json"))\n'})
    r2 = _by_file(out2)["hn.json"]
    assert r2["stale"] is True and "超期 1" in detail2, (r2, detail2)
    return {"series": r["series"], "stale_when_stopped": r2["stale"]}


def test_o_gap_wording():
    """宇宙缺口的口径说明（4741 mail#5076）：上游本就无该票时属正常，不是平台漏刷。"""
    detail, out = _run({"ff.json": {"ff": {"sh600000": [["2098-12-30", 1.0]],
                                           "sh600001": [["2098-12-30", 1.0]]}}},
                       {"s_ff": 'open(os.path.join(p, "ff.json"))\n'},
                       universe=["sh600000", "sh600001", "sh600002"])
    assert "宇宙缺口 1" in detail, detail
    assert "上游本就无该票数据时属正常" in detail, detail
    return {"detail": detail[:120]}


def test_l_future_dated_rows():
    rows = _rows("2098-12-20", 17, 1) + [["2099-06-30", 1.0, 2.0], ["2099-07-01", 1.0, 2.0]]
    detail, out = _run({"cf.json": {"cf": {"sh600000": rows}}},
                       {"s_cf": 'open(os.path.join(p, "cf.json"))\n'})
    r = _by_file(out)["cf.json"]
    assert r["future_rows"] == 2 and r["max_date"] == "2099-07-01", r
    assert "未来日期行 1" in detail and "cf.json(2行" in detail, detail
    return {"detail": detail}


if __name__ == "__main__":
    res = {}
    for name, fn in (("a_no_dir", test_a_no_dir), ("b_no_dependents", test_b_no_dependents),
                     ("c_daily_fresh", test_c_daily_fresh), ("d_daily_stale", test_d_daily_stale),
                     ("e_quarterly_within_cadence", test_e_quarterly_within_cadence),
                     ("f_quarterly_overdue", test_f_quarterly_overdue),
                     ("g_broken_json", test_g_broken_json), ("h_static_table", test_h_static_table),
                     ("i_universe_gap", test_i_universe_gap),
                     ("j_dependency_scan_forms", test_j_dependency_scan_forms),
                     ("m_dict_rows", test_m_dict_rows),
                     ("n_dict_rows_nested", test_n_dict_rows_with_nested_series),
                     ("o_gap_wording", test_o_gap_wording),
                     ("l_future_dated_rows", test_l_future_dated_rows),
                     ("k_full_check_ok_and_verdict", test_k_full_check_ok_and_verdict),
                     ("p_legacy_bars_files", test_p_legacy_bars_files_item)):
        res[name] = fn()
    print(json.dumps({"ok": True, "case": "fund_cache_freshness", "result": res}, ensure_ascii=False))
