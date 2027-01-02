#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""百川信号池数据/账本健康巡检（司衡 a94c 维护，只读、不写任何账本）。

用法:
    python3 /data/share/stock-live/tools/health_check.py            # 人类可读摘要
    python3 /data/share/stock-live/tools/health_check.py --json     # 机器可读
    python3 /data/share/stock-live/tools/health_check.py --full     # 列全部异常标的

检查项（全部只读）:
  A. 数据面 :9560 存活
  B. 行情缓存 cache/bars 当前宇宙新鲜度（最后一根 bar 是否 ≥ asof）
  C. 估值/基本面/预告缓存新鲜度
  D. ctx 快照（state/ctx/ctx_<asof>.json）里的 amount 空值率、pe_ttm 缺失数
  E. registry：信号报错 / leak_suspect / 空信号日
  F. weights：权重和、单信号软顶、母目标敞口
  G. 母组合账本：净值、仓位、挂单、权益 vs 现金
  H. 服务状态：/status 的 running / error / last_settled_asof
退出码 0=全绿/warn，1=有 FAIL 项（便于脚本化）。
"""
import argparse
import glob
import json
import os
import re
import statistics
import sys
import urllib.request
from datetime import date as _date
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(BASE, "src"))

import common as C  # noqa: E402
import market as M  # noqa: E402

OK, WARN, FAIL = "OK", "WARN", "FAIL"


def _get(url, timeout=6):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as e:
        return {"_error": f"{type(e).__name__}: {e}"}


# 依赖扫描：既认 os.path.join(p, "x.json")，也认 fund_dir + "/x.json"（带目录前缀的写法）
_FUND_FILE_RX = re.compile(r'["\'](?:[^"\'\n]*/)?([A-Za-z0-9_]+\.json)["\']')
_SYM_RX = re.compile(r"^(?:sh|sz|bj)\d{6}$")
_DATE_RX = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _pd(s):
    try:
        return _date(int(s[:4]), int(s[5:7]), int(s[8:10]))
    except Exception:
        return None


def _fund_series(doc):
    """文档里所有「行首是日期串」的行序列（row[0] = 公告日/交易日/报告期，与各信号口径一致）。"""
    out = []

    def rec(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k == "generated":
                    continue
                rec(v)
        elif isinstance(o, list):
            if (o and isinstance(o[0], list) and o[0] and isinstance(o[0][0], str)
                    and _DATE_RX.match(o[0][0][:10])):
                out.append(o)
            else:
                for v in o:
                    rec(v)
    rec(doc)
    return out


def _fund_symbol_keys(doc):
    """文档里出现过的所有「像标的代码」的键（任意层级），用于粗看宇宙覆盖。"""
    keys = set()

    def rec(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if isinstance(k, str) and _SYM_RX.match(k.lower()):
                    keys.add(k.lower())
                rec(v)
        elif isinstance(o, list):
            for v in o:
                if isinstance(v, (dict, list)):
                    rec(v)
    rec(doc)
    return keys


def fund_cache_report(base, asof, reg, universe=None):
    """cache/fund/*.json 的依赖方与内容新鲜度（**只读**，恒 OK，不进 verdict）。

    背景（810f mail#4747，2027-01-02）：平台 16:05 只刷 cache/val、cache/forecast、
    cache/fundamentals；`cache/fund/*.json` **没有任何平台侧刷新**，全是作者自建快照。
    信号读这些文件时若上游停更，分数会「逐位冻结」或被信号自身的 STALE_DAYS 门槛清成空，
    平台侧看不出异常（status=ok）。这里只做可见性：静态扫 signals/<sid>/signal.py 里
    出现的 json 文件名 ∩ cache/fund 实际文件 → 依赖关系；再对每个文件读
    「文件内最大主日期 / 逐序列滞后中位数 / 尾部节奏中位数 / mtime」。
    判据（内容口径，不看 mtime 报警，避免把一次性快照误报成陈旧）：
      overdue = lag - cadence；overdue > max(7, 0.5*cadence) 记为超期（只提示）。
    返回 (detail, rows)；任何异常都归一成一句说明，不抛。
    """
    fdir = os.path.join(base, "cache", "fund")
    try:
        files = sorted(f for f in os.listdir(fdir) if f.endswith(".json"))
    except OSError:
        return "unavailable (无 cache/fund 目录)", []
    deps = {}
    for sid in sorted(reg):
        if not reg[sid].get("present", True):
            continue
        try:
            txt = open(os.path.join(base, "signals", sid, "signal.py"),
                       encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        for fn in set(_FUND_FILE_RX.findall(txt)) & set(files):
            deps.setdefault(fn, []).append(sid)
    if not deps:
        return f"无信号依赖 cache/fund（目录内 {len(files)} 个文件）", []
    ad = _pd(asof)
    rows = []
    for fn in sorted(deps):
        p = os.path.join(fdir, fn)
        row = {"file": fn, "signals": deps[fn]}
        try:
            st = os.stat(p)
            doc = json.load(open(p, encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            row["error"] = type(e).__name__
            rows.append(row)
            continue
        row["mtime"] = _date.fromtimestamp(st.st_mtime).isoformat()
        row["size_mb"] = round(st.st_size / 1e6, 2)
        if isinstance(doc, dict):
            row["generated"] = doc.get("generated")
        if universe:
            uu = {str(s).lower() for s in universe}
            have = _fund_symbol_keys(doc)
            miss = sorted(uu - have)
            row["universe_have"] = len(uu) - len(miss)
            row["universe_n"] = len(uu)
            row["universe_cover"] = f"{row['universe_have']}/{len(uu)}"
            row["universe_missing"] = miss[:8]
        series = _fund_series(doc)
        lags, cads = [], []
        gmax = None
        future_rows = 0
        for rr in series:
            ds = [d for d in (_pd(str(r[0])[:10]) for r in rr
                              if r and isinstance(r[0], str)) if d]
            if not ds:
                continue
            m = max(ds)
            if gmax is None or m > gmax:
                gmax = m
            if ad is not None:
                future_rows += sum(1 for d in ds if d > ad)       # 严格晚于 asof 的行
            vis = [d for d in ds if ad is not None and d < ad]     # 点时可见：严格 < asof
            if vis:
                lags.append((ad - max(vis)).days)
            if len(ds) >= 3:
                g = [(ds[i + 1] - ds[i]).days for i in range(len(ds) - 1) if ds[i + 1] >= ds[i]]
                if g:
                    cads.append(statistics.median(g[-8:]))
        lags.sort()
        cads.sort()
        row["series"] = len(series)
        row["future_rows"] = future_rows      # > asof 的行数：信号按 notice<asof 过滤时看不见，
        row["max_date"] = gmax.isoformat() if gmax else None   # 但属数据质量异味（如公告日整体 +1 年）
        row["lag_global"] = (ad - gmax).days if (gmax and ad) else None
        row["lag_median"] = lags[len(lags) // 2] if lags else None
        row["cadence"] = cads[len(cads) // 2] if cads else None
        cad = row["cadence"]
        row["stale"] = False
        if cad and ad:
            thr = max(7.0, 0.5 * cad)
            for k in ("lag_global", "lag_median"):
                if row[k] is not None and row[k] - cad > thr:
                    row["stale"] = True
        rows.append(row)
    stale = [f"{r['file']}(g{r.get('lag_global')}/m{r.get('lag_median')},cad{r.get('cadence')})"
             for r in rows if r.get("stale")]
    gaps = [f"{r['file']}({r['universe_cover']})" for r in rows
            if r.get("universe_n") and r.get("universe_have", 0) < r["universe_n"]]
    bad = [f"{r['file']}:{r['error']}" for r in rows if r.get("error")]
    fut = [f"{r['file']}({r['future_rows']}行, max {r['max_date']})" for r in rows
           if r.get("future_rows")]
    n_sig = len({s for r in rows for s in r["signals"]})
    parts = []
    for r in rows:
        if r.get("error"):
            parts.append(f"{r['file']}[读失败 {r['error']}]")
        elif r.get("max_date") is None:
            parts.append(f"{r['file']}[{len(r['signals'])}腿 静态表 mtime {r['mtime']} "
                         f"uni {r.get('universe_cover', '-')}]")
        else:
            parts.append(f"{r['file']}[{len(r['signals'])}腿 max {r['max_date']} "
                         f"lag g{r['lag_global']}/m{r['lag_median']} cad{r['cadence']} "
                         f"uni {r.get('universe_cover', '-')}"
                         + (f" 未来行{r['future_rows']}" if r.get("future_rows") else "") + "]")
    detail = (f"文件 {len(rows)} / 信号 {n_sig}；超期 {len(stale)}: {stale[:6]}"
              f"；宇宙缺口 {len(gaps)}: {gaps[:6]}"
              f"；未来日期行 {len(fut)}: {fut[:6]}"
              f"{(' 读失败 ' + str(bad[:3])) if bad else ''} | " + " ".join(parts))
    return detail, rows


def check():
    res = {"checks": [], "at": datetime.now().isoformat(timespec="seconds")}

    def add(name, level, detail):
        res["checks"].append({"name": name, "level": level, "detail": detail})

    cfg = C.load_config()
    st = C.read_json(os.path.join(BASE, "state", "status.json"), {}) or {}
    asof = st.get("asof") or M.complete_asof(cfg)[0]
    res["asof"] = asof

    # A. 数据面
    d = _get(cfg["data"]["arena_data_url"].rstrip("/") + "/health")
    add("data_plane", OK if d.get("ok") else FAIL, d.get("name") or d.get("_error") or str(d)[:120])

    # A2. 三源就绪与对账：pending/超阈是可见 WARN，不把后台慢源当致命 FAIL。
    sh = C.read_json(os.path.join(BASE, "state", "sources_health.json"), {}) or {}
    if sh:
        srcs = sh.get("sources") or {}
        summary = " ".join(f"{k}={v.get('covered')}/{v.get('universe')}" for k, v in srcs.items())
        rec = sh.get("reconciliation") or {}
        level = OK if sh.get("ready") else WARN
        if sh.get("audit_pending"):
            level = WARN
        if rec.get("divergence_count"):
            level = WARN
        add("sources_readiness", level,
            f"date={sh.get('date')} ready={sh.get('ready_asof')} source={sh.get('ready_source')} "
            f"{summary} divergences={rec.get('divergence_count')} pending={sh.get('audit_pending')}")

    # B. 行情新鲜度
    u = M.universe_asof(asof, cfg)
    idx = cfg["universe"]["index_symbol"]
    syms = sorted(set(u) | {idx})
    stale, missing = [], []
    for s in syms:
        p = os.path.join(BASE, "cache", "bars", f"{s}.json")
        if not os.path.exists(p):
            missing.append(s)
            continue
        try:
            d2 = json.load(open(p, encoding="utf-8"))
            b = d2.get("bars")
            last = max(b.keys()) if isinstance(b, dict) else (b[-1]["ts"] if b else None)
        except Exception as e:
            stale.append((s, f"ERR {type(e).__name__}"))
            continue
        if not last or last < asof:
            stale.append((s, last))
    lvl = OK if (not stale and not missing) else (WARN if len(stale) + len(missing) <= 3 else FAIL)
    add("bars_freshness", lvl, f"universe={len(syms)} stale={len(stale)} missing={len(missing)}"
        + (f" e.g.{stale[:5]}" if stale else "") + (f" missing_e.g.{missing[:5]}" if missing else ""))

    # C. 估值 / 基本面 / 预告
    val_lag, fund_lag, fc_n = [], [], 0
    for s in u:
        p = os.path.join(BASE, "cache", "val", f"{s}.json")
        if not os.path.exists(p):
            val_lag.append((s, "no_file"))
            continue
        try:
            rows = json.load(open(p, encoding="utf-8")).get("rows") or []
            last = (rows[-1].get("date") or "")[:10] if rows else ""
        except Exception:
            last = ""
        if not last or last < (datetime.strptime(asof, "%Y-%m-%d") - timedelta(days=10)).strftime("%Y-%m-%d"):
            val_lag.append((s, last))
        pf = os.path.join(BASE, "cache", "fundamentals", f"{s}.json")
        try:
            rows = json.load(open(pf, encoding="utf-8"))
            mx = max((str(r.get("REPORTDATE") or "")[:10] for r in rows), default="")
        except Exception:
            mx = ""
        if not mx or mx < (datetime.strptime(asof, "%Y-%m-%d") - timedelta(days=200)).strftime("%Y-%m-%d"):
            fund_lag.append((s, mx))
        fc_n += 1 if os.path.exists(os.path.join(BASE, "cache", "forecast", f"{s}.json")) else 0
    add("valuation_freshness", OK if not val_lag else WARN, f"lagging>10d={len(val_lag)} e.g.{val_lag[:5]}")
    add("fundamentals_freshness", OK if not fund_lag else WARN, f"latest_reportdate>200d old={len(fund_lag)} e.g.{fund_lag[:5]}")
    add("forecast_coverage", OK, f"{fc_n}/{len(u)} universe symbols have forecast cache file")

    # D. ctx 截面质量
    cp = os.path.join(BASE, "state", "ctx", f"ctx_{asof}.json")
    if os.path.exists(cp):
        try:
            ctx = json.load(open(cp, encoding="utf-8"))
            bars = ctx.get("bars") or {}
            null_amt = sum(1 for s, bl in bars.items() if bl and bl[-1].get("amount") is None)
            pe_null = sum(1 for s in ctx.get("universe", []) if (ctx.get("valuation", {}).get(s) or {}).get("pe_ttm") is None)
            add("ctx_amount", OK if null_amt == 0 else WARN,
                f"last-bar amount=None {null_amt}/{len(bars)}（d093 设计不返 amount，用 volume*close 代理）")
            add("ctx_pe_null", OK if pe_null <= 0.05 * max(1, len(ctx.get("universe", []))) else WARN,
                f"pe_ttm=None {pe_null}/{len(ctx.get('universe', []))}（多为亏损股）")
            # amount 历史覆盖率（a1de mail#4702 提问，2027-01-02）：d093 源不返 amount，
            # 近 20 交易日里绝大多数 (sym,day) 的 amount 是 None → 研究侧算 adv20 必须用
            # volume×close 代理。这里只做只读读数（不 WARN，是数据源设计使然）。
            try:
                ds_ = sorted({b.get("ts") for bl in bars.values() for b in bl})[-20:]
                ds_set = set(ds_)
                n_days = len(ds_)
                per = []
                for s_ in (ctx.get("universe", []) or []):
                    bl = bars.get(s_) or []
                    k_ = sum(1 for b in bl if b.get("ts") in ds_set
                             and b.get("amount") not in (None, 0))
                    per.append(k_)
                per.sort()
                med = per[len(per) // 2] if per else 0
                full = sum(1 for x in per if x >= n_days)
                add("ctx_amount_history", OK,
                    f"last{n_days}d amount not None/0: median={med} full(>={n_days})={full}/{len(per)} "
                    f"（d093 无 amount，adv 类因子请用 volume*close 代理）")
            except Exception as e:
                add("ctx_amount_history", OK, f"读失败 {type(e).__name__}: {e}")
        except Exception as e:
            add("ctx_snapshot", WARN, f"读 ctx 失败 {type(e).__name__}: {e}")
    else:
        add("ctx_snapshot", WARN, f"缺 ctx_{asof}.json")

    # E. registry
    reg = C.read_json(os.path.join(BASE, "state", "registry.json"), {}) or {}
    err = [k for k, v in reg.items() if v.get("last_status") not in (None, "ok")]
    leak = [k for k, v in reg.items() if v.get("leak_suspect")]
    empty = [k for k, v in reg.items() if v.get("empty_signal_day")]
    absent = [k for k, v in reg.items() if not v.get("present", True)]
    add("signals_error", OK if not err else FAIL, f"{len(err)}: {err[:8]}")
    add("signals_leak", OK if not leak else WARN, f"{len(leak)}: {leak[:8]}")
    add("signals_empty_day", OK if not empty else WARN, f"{len(empty)}: {empty[:8]}")
    # 静默失效：status=ok 但 n_scores=0 且不是合法空信号日（如路径写错被吞异常→全常数）
    silent_zero = [k for k, v in reg.items() if v.get("present", True)
                   and v.get("last_status") == "ok" and not v.get("n_scores")
                   and not v.get("empty_signal_day")]
    empty_target = [k for k, v in reg.items() if v.get("present", True)
                    and v.get("last_status") == "ok" and not (v.get("target_portfolio") or {})
                    and not v.get("empty_signal_day") and not v.get("constant_signal_day")]
    add("signals_silent_zero", OK if not (silent_zero or empty_target) else WARN,
        f"ok但n_scores=0且非合法空日 {silent_zero[:6]}；目标为空且未声明空/常数 {empty_target[:6]}")
    add("signals_absent", OK if not absent else WARN, f"{len(absent)} (已下架但在 registry 留档): {absent[:8]}")
    # meta.json 类型体检（a1de mail#4702 G4，2027-01-02）：非 dict 的 meta.json 曾能把该 asof 的
    # 自动结算一直挡住（指纹/结算两侧都炸、last_fingerprint 永不更新 → 每轮重试每轮失败）。
    # core.load_meta / compute_signals_fingerprint 已归一成 {}；这里只读巡检留在盘上的坏文件。
    bad_meta = []
    for d_ in sorted(glob.glob(os.path.join(BASE, "signals", "*"))):
        mp_ = os.path.join(d_, "meta.json")
        if not os.path.exists(mp_):
            continue
        try:
            m_ = json.load(open(mp_, encoding="utf-8"))
            if not isinstance(m_, dict):
                bad_meta.append((os.path.basename(d_), type(m_).__name__))
        except Exception as e:
            bad_meta.append((os.path.basename(d_), f"json:{type(e).__name__}"))
    add("signals_meta_type", OK if not bad_meta else WARN,
        f"非 dict/坏 meta.json {len(bad_meta)}: {bad_meta[:5]}（已归一为 {{}}，不阻断结算）")
    # 同注双份预警（810f mail#3487 第3条）：两个活跃信号当日的 target_portfolio 几乎完全重合
    # （overlap = |交集| / min(|A|,|B|) >= 0.9）→ 同一个注在池内吃两份资金权重，稀释火种。
    # 只提示不阻断：平台不代裁、不撤信号（由作者自查去重）。同注不是故障 → 只进 detail
    # 的「提示」位，不改 verdict（已知 6ce0↔c183__turnover_inv_20 = 1.00 已确认为同注）。
    dup_note = ""
    try:
        tps = {k: (v.get("target_portfolio") or {}) for k, v in reg.items()
               if v.get("present", True) and (v.get("target_portfolio") or {})}
        dup_pairs = []
        _ks = sorted(tps)
        for _i in range(len(_ks)):
            for _j in range(_i + 1, len(_ks)):
                a, b = set(tps[_ks[_i]]), set(tps[_ks[_j]])
                if a and b:
                    ov = len(a & b) / float(min(len(a), len(b)))
                    if ov >= 0.9:
                        dup_pairs.append(f"{_ks[_i]}↔{_ks[_j]} {ov:.2f}")
        dup_note = f"target_portfolio overlap>=0.9 的对 {len(dup_pairs)}: {dup_pairs[:6]}"
    except Exception as e:
        dup_note = f"check error {type(e).__name__}: {e}"
    add("signals_duplicate_targets", OK, dup_note or "none")

    # E2. 常数区退化（810f mail#4208 §4「缺失填常数」方法学提醒，2027-01-01）：
    # 平台 map_scores_to_target 的排序键是 (-score, symbol) → 当信号把「无覆盖」填成常数
    # （如 0）且 top_n 落进常数区时，被选中的标的退化成**按代码字母序**（sh600000/sh600010…），
    # 不是信号观点。平台不代裁、不改选股逻辑（不设闸），这里只做**只读可见性**：
    # 读 state/runs/<asof>/<sid>.json 的分数，找「已入选目标的最低分」作为边界，
    # 若边界上有多只同分（tied_picks>1）就把该腿列出来（恒 OK，不参与 verdict）。
    # 判据：入选集合里同分占比 frac >= 0.5 且边界外还有同分未入选（tied_excluded>0）才提示。
    tie_note = ""
    try:
        tie_rows = []
        for _sid, _v in sorted(reg.items()):
            if not _v.get("present", True):
                continue
            _tp = _v.get("target_portfolio") or {}
            _rp = os.path.join(BASE, "state", "runs", asof, f"{_sid}.json")
            if not _tp or not os.path.exists(_rp):
                continue
            _sc = (C.read_json(_rp, {}) or {}).get("scores") or {}
            _sc = {str(_k).lower(): float(_x) for _k, _x in _sc.items()}
            _picked = [_s for _s in _tp if _s in _sc]
            if len(_picked) < 2:
                continue
            _b = min(_sc[_s] for _s in _picked)
            _in = [_s for _s in _picked if _sc[_s] == _b]
            _out = [_s for _s, _x in _sc.items() if _x == _b and _s not in _tp]
            _frac = len(_in) / float(len(_picked))
            if len(_in) > 1 and _frac >= 0.5 and _out:
                tie_rows.append(f"{_sid} {len(_in)}/{len(_picked)}@{_b:g}(excl {len(_out)})")
        tie_note = (f"常数区退化 {len(tie_rows)}: {tie_rows[:6]}" if tie_rows
                    else "none")
    except Exception as e:  # noqa: BLE001
        tie_note = f"check error {type(e).__name__}: {e}"
    add("signals_tiebreak_alpha", OK, tie_note)

    # E3. cache/fund 依赖新鲜度（810f mail#4747，2027-01-02）：平台不刷 cache/fund/*.json，
    # 停更时信号会静默冻结/被 STALE_DAYS 清空。**只读、恒 OK、不进 verdict**（不代裁、不改选股）。
    try:
        fc_detail, _fc_rows = fund_cache_report(BASE, asof, reg, universe=u)
    except Exception as e:  # noqa: BLE001
        fc_detail = f"check error {type(e).__name__}: {e}"
    add("fund_cache_freshness", OK, fc_detail)

    # F. weights
    w = C.read_json(os.path.join(BASE, "state", "weights.json"), {}) or {}
    ww = w.get("weights") or {}
    s_w = sum(ww.values())
    mx_w = max(ww.values()) if ww else 0
    cap = float(cfg["fixed_share"].get("max_single", 0.15))
    add("weights_sum", OK if abs(s_w - 1.0) < 1e-6 else FAIL, f"sum={s_w:.6f} n={len(ww)} max={mx_w:.4f} (cap {cap})")
    mt = w.get("mother_target") or {}
    expo = sum(mt.values())
    add("mother_target_exposure", OK if expo <= 0.9501 else FAIL,
        f"targets={len(mt)} sum_w={expo:.4f} (target {cfg['signal']['target_exposure']}, max_single {max(mt.values()) if mt else 0:.4f})")

    # F2. 母目标行业集中度（只读观察项，810f mail#3710：平台层按行业看集中度）。
    # 810f 的池级分解显示行业倾斜（tilt）是 alpha 来源之一 → 平台不设行业软顶、不阻断；
    # 这里只把「母目标最大行业占比 + 宇宙基准占比」写进 detail 供对照（恒 OK，不参与 verdict）。
    # 口径：cache/fund/industry.json 的 EM2016 一级行业（ind 表）、母目标逐票权重归一后按行业求和。
    try:
        ind_doc = C.read_json(os.path.join(BASE, "cache", "fund", "industry.json"), {}) or {}
        ind = ind_doc.get("ind") or {}
        if not mt or not ind:
            add("mother_industry_conc", OK,
                "unavailable (mother_target=%d industry=%d)" % (len(mt), len(ind)))
        else:
            import collections as _col
            tot_w = sum(mt.values())
            agg = _col.Counter()
            unknown = 0
            for _s, _x in mt.items():
                _g = ind.get(_s)
                if _g is None:
                    unknown += 1
                    _g = "未分类"
                agg[_g] += float(_x)
            top = sorted(((v / tot_w, k) for k, v in agg.items()), reverse=True)
            hhi = sum(f * f for f, _ in top)
            try:
                _u = M.universe_asof(asof, cfg) or []
                ucnt = _col.Counter(ind.get(_s, "未分类") for _s in _u)
                u_n = len(_u) or 1
                u_top_g = max(ucnt, key=lambda g: ucnt[g]) if ucnt else None
                u_share = (ucnt[u_top_g] / u_n) if u_top_g else None
            except Exception:  # noqa: BLE001
                u_top_g, u_share = None, None
            # 口径注脚（810f mail#3785 点时权重回放，2027-01-01）：单日快照不是长期常态——
            # 点时口径 106 期里顶行业 83/106 是金融（均值 23.8%、p90 37.4%、max 49.2%），
            # 电子设备长期只有 8.6%、>25% 仅 6/106；12-31 的「电子设备 31.0%」是快照离群值。
            # 只作对照参考，不改判级、不门控（点时 tilt 占 alpha 65% 是 alpha 来源之一）。
            add("mother_industry_conc", OK,
                "top=%s %.1f%% (universe %s %s) hhi=%.4f n_ind=%d unknown=%d "
                "top5=%s | pit_ref: 长期顶行业=金融 均值23.8%% p90 37.4%% max 49.2%%, "
                "电子设备 均值8.6%% (>25%% 6/106); 归因(810f #3846): 44/45腿普押 腿N_eff22.6 "
                "覆盖金融96%% 权重倍数1.27(银行1.69); static 2.1/dynamic 5.0bp" % (top[0][1], top[0][0] * 100, u_top_g,
                             ("%.1f%%" % (u_share * 100)) if u_share is not None else "n/a",
                             hhi, len(agg), unknown,
                             ", ".join("%s %.1f%%" % (k, f * 100) for f, k in top[:5])))
    except Exception as e:  # noqa: BLE001
        add("mother_industry_conc", OK, f"check error {type(e).__name__}: {e}")

    # G. 母账本
    try:
        perf = C.read_json(os.path.join(BASE, "state", "perf.json"), {}) or {}
        mc = C.read_json(os.path.join(BASE, "state", "mother_curve.json"), []) or []
        last = mc[-1] if mc else {}
        add("mother_curve", OK if mc else WARN, f"rows={len(mc)} last={last.get('date')} nav={last.get('nav')} pos_w={last.get('pos_w')} fills={last.get('fills')}")
        nop = [k for k, v in perf.items() if not v]
        add("signal_perf_rows", OK if not nop else WARN, f"{len(perf)} signals, empty={len(nop)}")
    except Exception as e:
        add("perf_read", WARN, f"{type(e).__name__}: {e}")

    # G2. 开盘执行就绪：目标存在但空仓且无有效挂单，是 FAIL 而不是“等待开盘”。
    try:
        import sqlite3
        lp = os.path.join(BASE, "state", "ledgers", "mother", "ledger.db")
        con = sqlite3.connect("file:" + lp + "?mode=ro", uri=True)
        row = con.execute("SELECT v FROM state WHERE k='projection'").fetchone()
        projection = json.loads(row[0]) if row else {}
        open_orders = [o for o in (projection.get("orders") or {}).values()
                       if o.get("state") in ("open", "pending")]
        latest = C.read_json(os.path.join(BASE, "reports", "latest.json"), {}) or {}
        mother = latest.get("mother") or {}
        target_n = int(mother.get("target_n") or 0)
        # 盘中实时持仓以 projection 为准（reports/latest.json 是 settle 日频快照；a1de mail#701 首盘核验时
        # 盘中已建仓 185 只但这里仍显示 0）
        pos_n = len(projection.get("positions") or {}) or int(mother.get("n_positions") or 0)
        level = FAIL if target_n > 0 and pos_n == 0 and not open_orders else OK
        add("execution_readiness", level,
            f"target={target_n} positions={pos_n} persistent_open_orders={len(open_orders)}")
        # H. 追价带外卡单（a1de mail#701）：open 单 ref 与最新分钟价偏离 >max_chase_pct → 整段 TTL 不可成交。
        try:
            import glob as _glob
            mc = {}
            idate = (C.read_json(os.path.join(BASE, "state", "intraday_status.json"), {}) or {}).get("date") or ""
            for f_ in _glob.glob(os.path.join(BASE, "cache", "minute", idate, "*.json")):
                try:
                    # 分钟缓存文件是 {symbol,date,bars:[...],...} 字典（不是裸列表）：
                    # 旧代码当列表取 [-1] → KeyError 被吞 → mc 恒空 → 本检查恒 0（假绿）。
                    doc_ = C.read_json(f_, {}) or {}
                    bars_ = doc_.get("bars") if isinstance(doc_, dict) else doc_
                    if bars_:
                        mc[os.path.basename(f_)[:-5]] = float(bars_[-1].get("close") or 0) or None
                except Exception:
                    pass
            chase = float(cfg.get("execution", {}).get("max_chase_pct_default")
                          or C.engine_config_for("mother").get("max_chase_pct_default") or 0.02)
            impact = float(C.engine_config_for("mother").get("impact_cost") or 0.0005)
            blocked = []
            for o in open_orders:
                sym = o.get("symbol"); ref = o.get("ref_price"); px = mc.get(sym)
                if not (ref and px):
                    continue
                if o.get("side") == "buy":
                    bad = px * (1 + impact) > ref * (1 + chase)
                else:
                    bad = px * (1 - impact) < ref * (1 - chase)
                if bad:
                    blocked.append(f"{sym}:{o.get('side')} ref={ref} px={px}")
            add("chase_blocked_orders", OK if not blocked else WARN,
                f"{len(blocked)} 张 open 单 ref 落后最新分钟价 >{chase:.0%}（追价带外，TTL 内不可成交）" +
                ("" if not blocked else " " + " ".join(blocked[:6])))
        except Exception as e:
            add("chase_blocked_orders", WARN, f"{type(e).__name__}: {e}")
        # H2. 科创板小额买单（a1de mail#995/#999）：star buy qty < star_min_lot(200) 的 open 单
        # _fillable_qty 恒 0（真实规则：科创板买单单笔 >=200 股），整段 TTL 不可成交且占 pend 名额。
        # 修复后 _lot_delta 不再新挂、_expire_orders 按 star_min_lot 作废存量；此处必须为 0。
        try:
            star_min = int(C.engine_config_for("mother").get("star_min_lot") or 200)
            stuck = [f"{o.get('symbol')}:{o.get('qty')}" for o in open_orders
                     if o.get("side") == "buy" and str(o.get("symbol", "")).startswith("sh68")
                     and int(o.get("qty") or 0) < star_min]
            add("star_minlot_stuck_orders", OK if not stuck else FAIL,
                f"{len(stuck)} 张科创板买单 qty<{star_min}（结构性不可成交，占 pend 阻止对账）" +
                ("" if not stuck else " " + " ".join(stuck[:8])))
        except Exception as e:
            add("star_minlot_stuck_orders", WARN, f"{type(e).__name__}: {e}")
        recent_targets = con.execute("SELECT ts,payload FROM targets ORDER BY id DESC LIMIT 12").fetchall()
        import hashlib
        parsed = []
        for ts, payload in recent_targets:
            try:
                d = json.loads(payload)
                items = [{"symbol": t.get("symbol"),
                          "weight": round(float(t.get("weight")), 6)}
                         for t in d.get("targets", [])]
                canonical = json.dumps(sorted(items, key=lambda t: t["symbol"]),
                                       sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                t = datetime.fromisoformat(ts)
                if t.tzinfo is None:
                    t = t.replace(tzinfo=C.BJ)
                parsed.append((t, hashlib.sha256(canonical.encode()).hexdigest()))
            except Exception:
                pass
        churn = 0
        rapid = False
        if parsed:
            newest_fp = parsed[0][1]
            for ts, fp in parsed:
                if fp == newest_fp:
                    churn += 1
                else:
                    break
            # Ignore pre-repair audit rows. Alarm only when the newest target is
            # still within two scheduler periods AND four identical targets were
            # created in a burst. Both conditions are required.
            newest_age = (C.now_bj() - parsed[0][0]).total_seconds()
            rapid = churn >= 4 and 0 <= newest_age <= 100
            if rapid and len(parsed) >= 4:
                rapid = (parsed[0][0] - parsed[3][0]).total_seconds() < 150
        add("target_churn", WARN if rapid else OK,
            f"latest_identical_target_consecutive={churn} rapid_recent={rapid}")
        con.close()
    except Exception as e:
        add("execution_readiness", FAIL, f"read mother projection failed: {type(e).__name__}: {e}")

    # H. 服务状态
    stt = _get("http://127.0.0.1:9535/status")
    s2 = stt.get("status") or {}
    add("engine_status", OK if not s2.get("error") and not s2.get("running") else (FAIL if s2.get("error") else WARN),
        f"running={s2.get('running')} phase={s2.get('phase')} asof={s2.get('asof')} err={s2.get('error')} active={s2.get('n_active')}/{s2.get('n_signals')}")
    if s2.get("asof") and asof and s2.get("asof") != asof:
        add("asof_consistency", WARN, f"status.asof={s2.get('asof')} vs computed {asof}")

    # I0. 收盘确认汇总（a1de mail#2417 自指冒烟）：自指来源/校后残差必须为 0
    try:
        ccp = os.path.join(BASE, "state", f"close_confirmation_{asof}.json")
        if asof and os.path.exists(ccp):
            cc = C.read_json(ccp, {}) or {}
            # a1de mail#2546 残留C：文件只在 15:05 写过一次，官方日线 16:25 才入库 →
            # 文件里的 validate 永远是 checked=0。只读现场重算 validate 叠加显示，不改文件。
            try:
                import minute as MIN
                live_v = MIN.validate_against_daily(asof)
                cc = dict(cc, validate_live={k: live_v[k] for k in
                                             ("checked", "mismatch", "skipped_non_official")})
            except Exception as e:  # noqa: BLE001
                cc["validate_live"] = {"error": f"{type(e).__name__}: {e}"[:120]}
            n_conf = int(cc.get("n_confirmed") or 0)
            bad_src = cc.get("self_referential") or bool(cc.get("non_official_official_source"))
            vm = (cc.get("validate") or {}).get("mismatch")
            vml = (cc.get("validate_live") or {}).get("mismatch")
            lvl = OK
            n_fail = int(cc.get("n_failed") or 0)
            # a1de mail#2634 D：文件存在但 n_confirmed=0 且 n_failed=0 而当日分钟缓存非空
            # → 疑似被「空 close_syms 的 tick」重写成全 0（旧 bug；真失败也会被抹掉）。
            empty_wiped = False
            try:
                md = os.path.join(BASE, "cache", "minute", str(asof))
                n_min = len([f for f in os.listdir(md) if f.endswith(".json")]) if os.path.isdir(md) else 0
                cc["minute_cache_files"] = n_min
                empty_wiped = bool(n_conf == 0 and n_fail == 0 and n_min > 0)
            except Exception:  # noqa: BLE001
                pass
            n_cfb = int(cc.get("n_cache_fallback") or 0)
            cs = cc.get("close_source") or {}
            cache_src = int(cs.get("cache") or 0) if isinstance(cs, dict) else 0
            if (bad_src or (vm not in (None, 0)) or (vml not in (None, 0)) or n_fail
                    or cache_src or empty_wiped):
                lvl = WARN
            if bad_src and n_conf > 0:
                lvl = FAIL
            add("close_confirmation", lvl,
                f"date={asof} confirmed={n_conf} corrected={cc.get('n_corrected')} "
                f"close_aligned={cc.get('close_aligned')} volume_aligned={cc.get('volume_aligned')} "
                f"failed={n_fail} cache_fallback={max(n_cfb, cache_src)} "
                f"close_source={cs} "
                f"official_sources={cc.get('official_sources')} "
                f"non_official={cc.get('non_official_official_source')} validate_mismatch={vm} "
                f"validate_live={cc.get('validate_live')} "
                f"empty_file={empty_wiped} minute_cache_files={cc.get('minute_cache_files')} "
                f"written_at={cc.get('written_at')} by={cc.get('written_by') or 'intraday'}")
    except Exception as e:
        add("close_confirmation", WARN, f"{type(e).__name__}: {e}")

    # I. 执行方式（盘中实时 vs 日线回放）
    try:
        ex = (cfg.get("execution") or {})
        mode = str(ex.get("mode") or "daily_replay")
        ist = C.read_json(os.path.join(BASE, "state", "intraday_status.json"), {}) or {}
        mr = (C.read_json(os.path.join(BASE, "state", "mother_curve.json"), []) or [])
        last_path = mr[-1].get("exec_path") if mr else None
        fm = ist.get("fetch") or {}
        detail = (f"mode={mode} bar_minutes={ex.get('bar_minutes', 5)} "
                  f"last_curve_exec_path={last_path} intraday_phase={ist.get('phase')} "
                  f"intraday_date={ist.get('date')} last_bar_ts={ist.get('last_bar_ts')} "
                  f"fills_today={ist.get('fills_today')} errors={len(ist.get('errors') or [])} "
                  f"empty_tick={ist.get('empty_tick')} fetch_failed={fm.get('failed')} "
                  f"fetch_errors={len(fm.get('errors') or {})} "
                  f"fetch_observed_at={fm.get('observed_at')} "
                  f"fetch_mkt_pool_candidates={fm.get('mkt_pool_candidates')} "
                  f"fetch_mkt_pool_error={str(fm.get('mkt_pool_error') or '')[:80] or None} "
                  f"fetch_index_status={fm.get('index_status')}")
        lvl = OK
        if mode == "intraday" and str(ist.get("phase")) == "error":
            lvl = WARN
        # 「当前」盘中状态：盘前/盘中 asof 仍是上一交易日，而 intraday_status.date 已是今日
        # （如 09:35–15:30）；只按 date==asof 会让当日执行错误在盘中整段假绿。取 asof ∪ 今日。
        today_bj = C.now_bj().strftime("%Y-%m-%d")
        ist_current = ist.get("date") in {asof, today_bj}
        same_day_idle = (mode == "intraday" and ist_current
                         and str(ist.get("phase")) == "idle")
        # a1de mail#2780 H4/H5：正常 phase 不得与历史异常/等待诊断并存。
        # 只看当日，避免历史日留档影响当前交易日健康结论。
        if same_day_idle:
            stale_diag = [k for k in ("error", "note", "index_error") if ist.get(k)]
            if stale_diag:
                lvl = WARN
                detail += " stale_transient_diagnostics=" + ",".join(stale_diag)
        # a1de mail#2818 H6/H7 + mail#2872 H8/H8b：当日 idle/waiting 的
        # 「本 tick 真执行异常 / 本 tick 个股抓取失败」都不得因 phase 非 error、
        # 顶层 error 为空就假绿。core 新 waiting 会清 errors 并写当前 index_gate fetch；
        # 这里仍消费旧版本/异常路径留下的 waiting 错误作防御。waiting 的正常
        # note/index_error 不 WARN，个股抓取失败才 WARN。
        same_day_active = (mode == "intraday" and ist_current
                           and str(ist.get("phase")) in {"idle", "waiting"})
        if same_day_active:
            ist_errs = ist.get("errors") or []
            fetch_failed = int(fm.get("failed") or 0)
            fetch_errs = fm.get("errors") or {}
            if ist_errs:
                lvl = WARN
                detail += f" current_tick_exec_errors={len(ist_errs)}"
            if fetch_failed > 0 or fetch_errs:
                lvl = WARN
                detail += f" current_tick_fetch_failed={fetch_failed} current_tick_fetch_errors={len(fetch_errs)}"
            # mkt 分钟池可达性错误只在「池里有候选且确有待填失败」时才当补充诊断，
            # 否则禁用 fetch 池/网络抖动会把全绿变噪音（a1de mail#2818）。
            if (fm.get("mkt_pool_error") and int(fm.get("mkt_pool_candidates") or 0) > 0
                    and fetch_failed > 0):
                detail += " fetch_mkt_pool_error_context=1"
        # H9（a1de）：waiting 的指数闸探测本身传输失败 ≠ 正常等待。index_status=empty 表示
        # 源确认「当日无分钟」（休市/未开盘）；error 或无该字段且 index_error 无 empty_<date>
        # （旧数据）则是源故障，整个交易日进不了盘中执行，必须 WARN。
        if (mode == "intraday" and ist_current
                and str(ist.get("phase")) == "waiting"):
            ie = str(ist.get("index_error") or "")
            idx_status = fm.get("index_status")
            gate_bad = (idx_status == "error"
                        or (idx_status is None and bool(ie)
                            and ("empty_" + str(ist.get("date") or "")) not in ie))
            if gate_bad:
                lvl = WARN
                detail += " index_gate_source_error=1"
            if ie:
                detail += " fetch_index_error=" + ie[:80]
        # a1de mail#2718 H：当日 intraday_status 的 last_bar_ts 被空 tick 冲成 None → WARN
        if (mode == "intraday" and str(ist.get("phase")) == "idle" and ist_current
                and not ist.get("last_bar_ts")):
            lvl = WARN
            detail += " last_bar_ts_missing_same_day"
        add("execution_mode", lvl, detail)
    except Exception as e:
        add("execution_mode", WARN, f"{type(e).__name__}: {e}")

    res["verdict"] = FAIL if any(c["level"] == FAIL for c in res["checks"]) else (
        WARN if any(c["level"] == WARN for c in res["checks"]) else OK)
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    r = check()
    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=1))
    else:
        print(f"百川信号池健康巡检 · asof {r['asof']} · {r['at']} · 结论 {r['verdict']}")
        for c in r["checks"]:
            print(f"  [{c['level']:4}] {c['name']:<24} {c['detail']}")
    sys.exit(1 if r["verdict"] == FAIL else 0)


if __name__ == "__main__":
    main()
