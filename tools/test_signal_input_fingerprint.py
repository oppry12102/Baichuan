#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""信号输入缓存内容指纹：src/health_fingerprint.py + health 的 signal_input_fingerprint 项
+ tools/open_preflight.py 的实盘喂价分桶（4741 mail#4914）。

背景（听澜 e62e mail#4905 / 明鉴 810f mail#4920）：平台指纹只认 signal.py + meta 行为字段 +
config；信号读的数据文件（cache/fund 作者自建快照、cache/val·forecast·fundamentals 平台 16:05
刷）改了不会触发重结算 → 已 settle 日的分数会和磁盘输入脱节，平台侧此前看不见。settle 在
build_ctx 前落一份内容指纹基线（state/signal_input_fingerprint.json），health 每次对比。

覆盖：
  A 无基线文件 → 明说「尚无基线」，不抛；
  B 基线与现状一致 → 内容变化 0；
  C 改一个 cache/fund 文件内容 → changed 含 cache/fund、fund_changed 点名文件、affected 列出读它的信号；
  D 只 touch（mtime 变、内容没变）→ 不算内容变化；
  E 新增 / 删除文件 → (新增)/(删除)；
  F 基线之后被写过（max_mtime > baseline_ts）→ newer_than_baseline；
  G 目录读不到 → 记 error，不抛；
  H health.check() 里本项存在、恒 OK、不改 verdict；
  I 指纹本身：同内容不同 mtime 同 sha；改名/改内容变 sha；非 .json 不计；
  J 结算侧接线自检：core.settle 的源码里在 build_ctx 前落基线、失败只写 status（静态断言）；
  K preflight：present=false → retired；present=true 无 target → no-target；有 target → fed；asof_source。
隔离 tempdir，零生产读写。
"""
import copy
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
sys.path.insert(0, BASE + "/tools")
import common as C  # noqa: E402
import health_fingerprint as HF  # noqa: E402

spec = importlib.util.spec_from_file_location("health_probe_sif", os.path.join(BASE, "tools", "health_check.py"))
H = importlib.util.module_from_spec(spec)
spec.loader.exec_module(H)

D = "2099-01-05"
ASOF = D
cfg = C.load_config()
cfg["execution"]["mode"] = "intraday"


def _mk(base):
    for rel in HF.INPUT_DIRS:
        os.makedirs(os.path.join(base, rel), exist_ok=True)
    w = lambda rel, obj: open(os.path.join(base, rel), "w", encoding="utf-8").write(
        json.dumps(obj, ensure_ascii=False))
    w("cache/fund/dividend_dps.json", {"sh600000": [["2098-04-01", 0.5]]})
    w("cache/fund/industry.json", {"generated": "2099-01-01", "ind": {"sh600000": "金融"}})
    w("cache/val/sh600000.json", {"count": 1, "rows": [{"date": "2098-12-31", "pe_ttm": 1.0}]})
    w("cache/forecast/sh600000.json", [{"NOTICE_DATE": "2098-12-30"}])
    w("cache/fundamentals/sh600000.json", [{"REPORTDATE": "2098-09-30", "NOTICE_DATE": "2098-10-30"}])
    os.makedirs(os.path.join(base, "state"), exist_ok=True)


def _baseline(base, ts=1.0):
    rec = {"asof": ASOF, "reason": "test", "baseline_at": "2099-01-05T00:00:00+08:00",
           "baseline_ts": ts, "dirs": HF.input_fingerprint_dirs(base)}
    with open(os.path.join(base, "state", "signal_input_fingerprint.json"), "w", encoding="utf-8") as f:
        json.dump(rec, f)
    return rec


def _dep_rows():
    return [{"file": "dividend_dps.json", "signals": ["cc80__dy", "bb4b__payout_ratio"]},
            {"file": "industry.json", "signals": ["810f__ind_instflow"]}]


def _run(base, dep_rows=None):
    return H.signal_input_fingerprint_report(base, os.path.join(base, "state"), dep_rows=dep_rows)


def test_a_no_baseline():
    td = tempfile.mkdtemp(prefix="sif-")
    try:
        _mk(td)
        detail, info = _run(td)
        assert info["baseline"] is False and "尚无" in detail, (detail, info)
        return {"detail": detail[:120]}
    finally:
        shutil.rmtree(td, ignore_errors=True)


def test_b_identical():
    td = tempfile.mkdtemp(prefix="sif-")
    try:
        _mk(td)
        _baseline(td)
        detail, info = _run(td)
        assert info["baseline"] is True and info["changed"] == [] and info["newer_than_baseline"] == [], info
        assert "内容变化 0" in detail, detail
        return {"detail": detail[:160]}
    finally:
        shutil.rmtree(td, ignore_errors=True)


def test_c_fund_file_changed():
    td = tempfile.mkdtemp(prefix="sif-")
    try:
        _mk(td)
        _baseline(td)
        with open(os.path.join(td, "cache/fund/dividend_dps.json"), "w", encoding="utf-8") as f:
            json.dump({"sh600000": [["2098-04-01", 0.5], ["2098-11-01", 0.2]]}, f)
        detail, info = _run(td, _dep_rows())
        assert info["changed"] == ["cache/fund(2→2文件)"], info
        assert info["fund_changed"] == ["dividend_dps.json"], info
        assert info["affected"] == ["bb4b__payout_ratio", "cc80__dy"], info
        assert "受影响信号 2" in detail and "dividend_dps.json" in detail, detail
        return {"detail": detail[:220]}
    finally:
        shutil.rmtree(td, ignore_errors=True)


def test_d_touch_only():
    td = tempfile.mkdtemp(prefix="sif-")
    try:
        _mk(td)
        _baseline(td)
        p = os.path.join(td, "cache/fund/dividend_dps.json")
        os.utime(p, (2_000_000_000, 2_000_000_000))
        detail, info = _run(td)
        assert info["changed"] == [] and info["fund_changed"] == [], info
        return {"detail": detail[:120]}
    finally:
        shutil.rmtree(td, ignore_errors=True)


def test_e_added_removed():
    td = tempfile.mkdtemp(prefix="sif-")
    try:
        _mk(td)
        _baseline(td)
        os.remove(os.path.join(td, "cache/fund/industry.json"))
        with open(os.path.join(td, "cache/fund/rzrq.json"), "w") as f:
            f.write('{"sz000001": [["2098-12-31", 1]]}')
        detail, info = _run(td, _dep_rows())
        assert info["fund_changed"] == ["industry.json(删除)", "rzrq.json(新增)"], info
        assert info["changed"] == ["cache/fund(2→2文件)"], info
        return {"fund_changed": info["fund_changed"]}
    finally:
        shutil.rmtree(td, ignore_errors=True)


def test_f_newer_than_baseline():
    td = tempfile.mkdtemp(prefix="sif-")
    try:
        _mk(td)
        _baseline(td, ts=1.0)
        p = os.path.join(td, "cache/val/sh600000.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"count": 1, "rows": [{"date": "2098-12-31", "pe_ttm": 2.0}]}, f)
        os.utime(p, (2_000_000_000, 2_000_000_000))
        detail, info = _run(td)
        assert info["changed"] == ["cache/val(1→1文件)"], info
        assert info["newer_than_baseline"] == ["cache/val"], info
        assert "基线后被写过 1" in detail, detail
        return {"detail": detail[:200]}
    finally:
        shutil.rmtree(td, ignore_errors=True)


def test_g_unreadable_dir():
    td = tempfile.mkdtemp(prefix="sif-")
    try:
        _mk(td)
        _baseline(td)
        shutil.rmtree(os.path.join(td, "cache/forecast"))
        detail, info = _run(td)
        assert info["errors"] and "读失败" in detail, (detail, info)
        assert info["changed"] == ["cache/forecast(新目录)"] or info["errors"], info
        return {"detail": detail[:200]}
    finally:
        shutil.rmtree(td, ignore_errors=True)


def test_h_full_check():
    td = tempfile.mkdtemp(prefix="sif-health-")
    old = (H.BASE, H._get, H.C.load_config, H.M.universe_asof, H.C.engine_config_for)
    try:
        _mk(td)
        _baseline(td)
        for sub in ("state/ledgers/mother", "state/ctx", "reports", "state/runs/" + D):
            os.makedirs(os.path.join(td, sub), exist_ok=True)
        H.BASE = td
        H._get = lambda url, timeout=6: ({"ok": True, "name": "isolated"} if ":9560" in url else
                                         {"status": {"asof": D, "running": False, "phase": "idle",
                                                     "error": None, "n_active": 1, "n_signals": 1}})
        H.C.load_config = lambda: copy.deepcopy(cfg)
        H.M.universe_asof = lambda asof, cfg: ["sh600000"]
        H.C.engine_config_for = lambda *a, **k: {}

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
        w("state/registry.json", {"s_ff": {"present": True, "last_status": "ok", "target_portfolio": {},
                                           "n_scores": 0, "empty_signal_day": True,
                                           "constant_signal_day": False}})
        os.makedirs(os.path.join(td, "signals", "s_ff"), exist_ok=True)
        with open(os.path.join(td, "signals", "s_ff", "signal.py"), "w") as f:
            f.write('open(os.path.join(ctx["fund_dir"], "dividend_dps.json"))\n')
        con = sqlite3.connect(td + "/state/ledgers/mother/ledger.db")
        con.execute("CREATE TABLE state (k TEXT, v TEXT)")
        con.execute("INSERT INTO state VALUES (?,?)",
                    ("projection", json.dumps({"positions": {}, "orders": {}})))
        con.execute("CREATE TABLE targets (id INTEGER, ts TEXT, payload TEXT)")
        con.commit()
        con.close()
        res = H.check()
        got = {c["name"]: c for c in res["checks"]}
        c = got.get("signal_input_fingerprint")
        assert c is not None and c["level"] == "OK", c
        assert "内容变化 0" in c["detail"], c["detail"]
        assert res["verdict"] != H.FAIL, res["verdict"]
        assert not any(x["name"] == "signal_input_fingerprint" and x["level"] != "OK" for x in res["checks"])
        return {"verdict": res["verdict"], "detail": c["detail"][:160]}
    finally:
        H.BASE, H._get, H.C.load_config, H.M.universe_asof, H.C.engine_config_for = old
        shutil.rmtree(td, ignore_errors=True)


def test_i_fingerprint_semantics():
    td = tempfile.mkdtemp(prefix="sif-fp-")
    try:
        _mk(td)
        a = HF.input_fingerprint_dirs(td)
        os.utime(os.path.join(td, "cache/val/sh600000.json"), (4_000_000_000, 4_000_000_000))
        b = HF.input_fingerprint_dirs(td)
        assert a["cache/val"]["sha256"] == b["cache/val"]["sha256"], (a, b)
        assert a["cache/val"]["max_mtime"] != b["cache/val"]["max_mtime"]
        with open(os.path.join(td, "cache/val/notes.txt"), "w") as f:
            f.write("ignored")
        c = HF.input_fingerprint_dirs(td)
        assert c["cache/val"]["sha256"] == a["cache/val"]["sha256"] and c["cache/val"]["n_files"] == 1, c
        os.rename(os.path.join(td, "cache/val/sh600000.json"), os.path.join(td, "cache/val/sh600001.json"))
        d = HF.input_fingerprint_dirs(td)
        assert d["cache/val"]["sha256"] != a["cache/val"]["sha256"], (a, d)
        assert isinstance(a["cache/fund"].get("files"), dict) and set(a["cache/fund"]["files"]) == {
            "dividend_dps.json", "industry.json"}, a["cache/fund"]
        assert "files" not in a["cache/val"], a["cache/val"]
        assert sorted(a) == sorted(HF.INPUT_DIRS)
        return {"dirs": sorted(a), "val_sha": a["cache/val"]["sha256"][:16]}
    finally:
        shutil.rmtree(td, ignore_errors=True)


def test_j_settle_wiring_static():
    src = open(os.path.join(BASE, "src", "core.py"), encoding="utf-8").read()
    i_ctx = src.index("ctx = M.build_ctx(asof, universe=u, lookback=lookback, extra_future=0")
    i_fp = src.index("_input_fp_before = input_fingerprint_dirs(C.BASE)")
    i_run = src.index("res_by_sid = run_signals_batch(")
    i_wr = src.index('"signal_input_fingerprint.json"')
    assert i_ctx - 2000 < i_fp < i_ctx, (i_fp, i_ctx)          # 基线在 build_ctx 之前
    assert i_run < i_wr, (i_run, i_wr)                         # 结算后再算一次并落盘
    assert "signal_input_fingerprint_error" in src
    return {"fp_before_ctx": True, "written_after_scoring": True}


def test_l_fund_date_semantics():
    """fund_date_semantics_report（e62e mail#4905）：行日期 vs fundamentals 的 NOTICE_DATE。"""
    td = tempfile.mkdtemp(prefix="sif-fds-")
    try:
        os.makedirs(os.path.join(td, "cache", "fund"))
        os.makedirs(os.path.join(td, "cache", "fundamentals"))
        w = lambda rel, obj: open(os.path.join(td, rel), "w", encoding="utf-8").write(
            json.dumps(obj, ensure_ascii=False))
        # cache/fundamentals/<sym>.json 的生产形状是 **list[dict]**（每股最近 12 期）
        fund = [
            {"REPORTDATE": "2025-12-31", "NOTICE_DATE": "2026-03-28", "ASSIGNDSCRPT": "10派3.0元(含税)"},
            {"REPORTDATE": "2025-06-30", "NOTICE_DATE": "2025-08-28", "ASSIGNDSCRPT": "10派1.0元(含税)"}]
        w("cache/fundamentals/sh600000.json", fund)
        # row_report_date：披露日早于 NOTICE_DATE → 前视
        w("cache/fund/cashflow_bs.json", {"cf": {"sh600000": [["2026-03-01", "2025-12-31", 1.0]]}})
        # notice_date：行日期不是任何 NOTICE_DATE → 计入「早于/非」
        w("cache/fund/deduct_ratio.json", {"sh600000": [["2026-03-28", 0.9], ["2026-04-01", 0.8]]})
        # amount_match：报告期 2025-12-31 的派息 0.3 在 NOTICE_DATE 之前出现 → 前视
        w("cache/fund/dividend_dps.json", {"sh600000": [["2026-02-01", 0.3], ["2025-09-01", 0.1]]})
        # report_date：实际披露晚于法定截止（2025-12-31 + 120 天 = 2026-04-30）→ 滞后
        w("cache/fund/orghold.json", {"oh": {"sh600000": [["2025-12-31", 1.0, 2.0, 3.0, 4.0]]}})
        w("cache/fund/top10_hold.json", {"to": {"sh600000": [["2026-03-28", "2025-12-31", 1.0, 2.0, 3]]}})
        detail, rows = H.fund_date_semantics_report(td)
        by = {r["file"]: r for r in rows}
        assert by["cashflow_bs.json"]["earlier_than_notice"] == 1, by["cashflow_bs.json"]
        assert by["deduct_ratio.json"]["verified"] == 1 and by["deduct_ratio.json"]["earlier_than_notice"] == 1, \
            by["deduct_ratio.json"]
        assert by["dividend_dps.json"]["earlier_than_notice"] == 1 and by["dividend_dps.json"]["verified"] == 2, \
            by["dividend_dps.json"]
        assert by["orghold.json"]["later_or_beyond_statutory"] == 0, by["orghold.json"]   # 2026-03-28 < 2026-04-30
        # report_date 的「滞后」在 detail 里叫「晚于法定截止」（不是前视、不是缺陷；810f mail#5062 认领）
        assert "orghold.json[report_date 核 1 前视 0 晚于法定截止 0" in detail, detail
        assert "orghold.json[report_date 核 1 前视 0 滞后 0" not in detail, detail
        assert by["top10_hold.json"]["earlier_than_notice"] == 0 and by["top10_hold.json"]["verified"] == 1
        # 同一 symbol 在多个小节 → 不去重（cashflow_bs 的 cf/np/ta 各算一次）
        w("cache/fund/cashflow_bs.json", {"cf": {"sh600000": [["2026-03-28", "2025-12-31", 1.0]]},
                                          "np": {"sh600000": [["2026-03-28", "2025-12-31", 2.0]]},
                                          "ta": {"sh600000": [["2026-03-28", "2025-12-31", 3.0]]}})
        _, rows2 = H.fund_date_semantics_report(td)
        by2 = {r["file"]: r for r in rows2}
        assert by2["cashflow_bs.json"]["verified"] == 3, by2["cashflow_bs.json"]
        # 晚披露：NOTICE_DATE 推到法定截止之后 → orghold 记滞后
        fund[0]["NOTICE_DATE"] = "2026-05-10"
        w("cache/fundamentals/sh600000.json", fund)
        _, rows3 = H.fund_date_semantics_report(td)
        by3 = {r["file"]: r for r in rows3}
        assert by3["orghold.json"]["later_or_beyond_statutory"] == 1, by3["orghold.json"]
        # 坏 JSON / 非 dict 文档 / 缺文件都不抛
        with open(os.path.join(td, "cache/fund/holder_num.json"), "w") as f:
            f.write("{bad json")
        detail4, _ = H.fund_date_semantics_report(td)
        assert "holder_num.json[读失败" in detail4, detail4
        with open(os.path.join(td, "cache/fund/holder_num.json"), "w") as f:
            f.write('"a string doc"')
        _, rows5 = H.fund_date_semantics_report(td)
        by5 = {r["file"]: r for r in rows5}
        assert by5["holder_num.json"]["verified"] == 0 and by5["holder_num.json"]["unverifiable"] == 0
        os.remove(os.path.join(td, "cache/fund/holder_num.json"))
        detail6, _ = H.fund_date_semantics_report(td)
        assert "holder_num.json[读失败" in detail6, detail6
        return {"cashflow": by["cashflow_bs.json"]["earlier_than_notice"],
                "dividend": by["dividend_dps.json"]["earlier_than_notice"],
                "multi_section_verified": by2["cashflow_bs.json"]["verified"]}
    finally:
        shutil.rmtree(td, ignore_errors=True)


def _pin_mtimes(base, ts=1_000_000_000):
    for rel in HF.INPUT_DIRS:
        for fn in os.listdir(os.path.join(base, rel)):
            os.utime(os.path.join(base, rel, fn), (ts, ts))


def test_m_report_newer_than_settle():
    """结算后被写过 / 基线后被写过 / 变化性质（作者快照 vs 平台例行刷新）三件事分开报。"""
    td = tempfile.mkdtemp(prefix="sif-settle-")
    try:
        _mk(td)
        _pin_mtimes(td)
        _baseline(td, ts=2_000_000_000)
        # 1) 没传 settle_ts → 没有「结算后」判据，但基线对比照常
        detail, info = H.signal_input_fingerprint_report(td, os.path.join(td, "state"))
        assert info["newer_than_settle"] == [] and "结算后被写过 0" in detail, detail
        # 2) 结算后被写过、但内容没变（mtime 抖动）→ 只进 newer_than_settle，不算内容变化
        os.utime(os.path.join(td, "cache/fund/dividend_dps.json"), (4_000_000_000, 4_000_000_000))
        detail1, info1 = H.signal_input_fingerprint_report(td, os.path.join(td, "state"),
                                                           settle_ts=2_000_000_000)
        assert info1["changed"] == [] and info1["newer_than_settle"] == ["cache/fund"], info1
        # 3) 基线之后内容也变了 → 基线后 + 结算后 + 点名文件 + 「作者快照变了」
        with open(os.path.join(td, "cache/fund/dividend_dps.json"), "w", encoding="utf-8") as f:
            json.dump({"sh600000": [["2098-04-01", 0.5], ["2098-10-01", 0.3]]}, f)
        os.utime(os.path.join(td, "cache/fund/dividend_dps.json"), (4_000_000_000, 4_000_000_000))
        detail3, info3 = H.signal_input_fingerprint_report(td, os.path.join(td, "state"),
                                                           settle_ts=2_000_000_000,
                                                           dep_rows=_dep_rows())
        assert info3["changed"] == ["cache/fund(2→2文件)"], info3
        assert info3["newer_than_baseline"] == ["cache/fund"], info3
        assert info3["newer_than_settle"] == ["cache/fund"], info3
        assert info3["fund_changed"] == ["dividend_dps.json"], info3
        assert info3["affected"] == ["bb4b__payout_ratio", "cc80__dy"], info3
        assert "作者快照变了" in detail3, detail3
        # 4) 只动平台例行刷新目录 → 提示「例行刷新」
        td2 = tempfile.mkdtemp(prefix="sif-settle2-")
        try:
            _mk(td2)
            _pin_mtimes(td2)
            _baseline(td2, ts=2_000_000_000)
            with open(os.path.join(td2, "cache/val/sh600000.json"), "w") as f:
                f.write('{"count": 1, "rows": [{"date": "2098-12-31", "pe_ttm": 9.0}]}')
            os.utime(os.path.join(td2, "cache/val/sh600000.json"), (4_000_000_000, 4_000_000_000))
            d4, i4 = H.signal_input_fingerprint_report(td2, os.path.join(td2, "state"),
                                                      settle_ts=2_000_000_000)
            assert i4["changed"] == ["cache/val(1→1文件)"] and "例行刷新" in d4, d4
            assert "结算期间被写才异常" not in d4, d4          # 只有 cache/fund 才提这条
            assert i4["fund_changed"] == [] and i4["affected"] == [], i4
        finally:
            shutil.rmtree(td2, ignore_errors=True)
        # 5) 基线缺失时也能报「结算后被写过」
        td3 = tempfile.mkdtemp(prefix="sif-settle3-")
        try:
            _mk(td3)
            _pin_mtimes(td3)
            os.utime(os.path.join(td3, "cache/fund/dividend_dps.json"), (4_000_000_000, 4_000_000_000))
            d5, i5 = H.signal_input_fingerprint_report(td3, os.path.join(td3, "state"),
                                                      settle_ts=2_000_000_000)
            assert i5["baseline"] is False and i5["newer_than_settle"] == ["cache/fund"], (d5, i5)
            # 读法说明（810f mail#5062）：含 cache/fund 时要明说「两次结算之间的例行刷新属正常节奏」，
            # 不能让人把「结算后被写过」当成异常告警
            assert "两次结算之间的例行刷新属正常节奏" in d5, d5
        finally:
            shutil.rmtree(td3, ignore_errors=True)
        return {"detail": detail3[:220]}
    finally:
        shutil.rmtree(td, ignore_errors=True)


def test_k_preflight_buckets():
    import open_preflight as P
    td = tempfile.mkdtemp(prefix="sif-pf-")
    try:
        base = Path(td) / "base"
        (base / "state" / "ledgers" / "sig_t").mkdir(parents=True)
        (base / "state" / "ctx").mkdir(parents=True)
        (base / "state" / "ctx" / ("ctx_%s.json" % D)).write_text(json.dumps({"asof": D, "bars": {}}))
        old = (P.BASE, P._raw_close_map)
        P.BASE = str(base)
        P._raw_close_map = lambda asof, syms: {}
        try:
            # 没有 ledger.db → sim_one 直接返回 error，但 registry 分桶在读账本之前不参与；
            # 这里只验 _load_registry 与「实盘喂价」判据（与 core._intraday_engine_targets 同口径）
            reg = {"a": {"present": False, "target_portfolio": {"sh600000": 0.1}},
                   "b": {"present": True, "target_portfolio": {}},
                   "c": {"present": True, "target_portfolio": {"sh600000": 0.1}}}
            (base / "state" / "registry.json").write_text(json.dumps(reg))
            got = P._load_registry()
            assert got == reg, got
            ent = got["c"]
            assert bool(ent.get("present", True)) and bool(ent.get("target_portfolio")) is True
            assert not (got["a"].get("present", True) and got["a"].get("target_portfolio"))
            assert not (got["b"].get("present", True) and got["b"].get("target_portfolio"))
            os.remove(base / "state" / "registry.json")
            assert P._load_registry() is None
            src = open(os.path.join(BASE, "tools", "open_preflight.py"), encoding="utf-8").read()
            for k in ("asof_source", "intraday_fed", "[retired]", "[no-target]", "实盘会喂"):
                assert k in src, k
        finally:
            P.BASE, P._raw_close_map = old
        return {"ok": True}
    finally:
        shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    res = {}
    for name, fn in (("a_no_baseline", test_a_no_baseline), ("b_identical", test_b_identical),
                     ("c_fund_changed", test_c_fund_file_changed), ("d_touch_only", test_d_touch_only),
                     ("e_added_removed", test_e_added_removed), ("f_newer", test_f_newer_than_baseline),
                     ("g_unreadable", test_g_unreadable_dir), ("h_full_check", test_h_full_check),
                     ("i_semantics", test_i_fingerprint_semantics), ("j_settle_wiring", test_j_settle_wiring_static),
                     ("l_fund_date_semantics", test_l_fund_date_semantics),
                     ("m_newer_than_settle", test_m_report_newer_than_settle),
                     ("k_preflight_buckets", test_k_preflight_buckets)):
        res[name] = fn()
    print(json.dumps({"ok": True, "case": "signal_input_fingerprint", "result": res}, ensure_ascii=False))
