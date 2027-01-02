#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stock-live 百川信号池主核心（纯 Python 进程内驱动原版 arena_engine.Engine）。

职责：
- 扫描 signals/<sid>/signal.py（无审批上架，sha256 变更自动重做未来函数行为检查）；
- 子进程沙箱批量打分 → 各信号 top-N 多头目标组合（权益敞口 target_exposure，禁止纯现金装死）；
- 进程内为每个信号与母组合各维护一台官方 Engine（独立 SQLite WAL 账本、T+1、整手、费用、公司行动），
  按 open_next 口径逐日推进：d 日开盘撮合昨日目标 → d 日收盘记账 → 在 asof 收盘提交新目标；
- Fixed Share 连续资金权重（无 min_obs 硬门、α 火种、单信号软顶、leak 自动剔除与自愈回归）；
- 母组合目标 = Σ w_i × 信号i目标组合，交母组合 Engine 真撮合；
- 幂等：进度落各 Engine 自带 SQLite state 表，重复运行不重喂 bar、不重决策；重决策先撤挂单；
- 产出归因简报（reports/）与看板数据（web/board.json），并直接 peer 投递给 agents.json 里的研究员。
"""
import fcntl
import glob
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

import common as C
import market as M
import allocator as A
import minute as MIN

def _derive_state_paths(base):
    """九个 state 路径常量由 base 派生的唯一来源（anchor_base 与 import 时共用）。"""
    sd = os.path.join(base, "state")
    return {
        "STATE_DIR": sd,
        "LEDGERS_DIR": os.path.join(sd, "ledgers"),
        "REGISTRY_P": os.path.join(sd, "registry.json"),
        "PERF_P": os.path.join(sd, "perf.json"),
        "MCURVE_P": os.path.join(sd, "mother_curve.json"),
        "WEIGHTS_P": os.path.join(sd, "weights.json"),
        "STATUS_P": os.path.join(sd, "status.json"),
        "LOCK_P": os.path.join(sd, ".settle.lock"),
        "INTRADAY_STATUS_P": os.path.join(sd, "intraday_status.json"),
    }


_PATH_CONSTS = ("STATE_DIR", "LEDGERS_DIR", "REGISTRY_P", "PERF_P", "MCURVE_P",
                "WEIGHTS_P", "STATUS_P", "LOCK_P", "INTRADAY_STATUS_P")
_ANCHOR_BASE = C.BASE
globals().update(_derive_state_paths(_ANCHOR_BASE))


def anchor_base(base=None, force=False):
    """把九个 state 路径常量随 C.BASE 重锚（a1de mail#3518 新发现1）。

    背景：这九个常量在 import 时按当时的 C.BASE 算好并冻结；之后任何 `C.BASE = td`
    的隔离调用（新测试/探针）都不会改动它们 → K.settle()/K.write_status() 会静默
    写进生产 state/（LOCK_P 还是裸 open，打桩 atomic_write_json 也拦不住）。
    修法：每次调用入口先 anchor_base()——若某常量仍等于「上次锚定的 base 派生值」（即
    没人显式改过它），就随当前 C.BASE 重锚；被显式改过（测试里 K.STATE_DIR = ... 的
    老写法）则原样保留，不破坏既有隔离用例。C.BASE 没变时是常数时间 no-op。
    """
    global _ANCHOR_BASE
    b = base or C.BASE
    changed = []
    if b != _ANCHOR_BASE or force:
        old_d = _derive_state_paths(_ANCHOR_BASE)
        new_d = _derive_state_paths(b)
        for k in _PATH_CONSTS:
            if force or globals()[k] == old_d[k]:
                globals()[k] = new_d[k]
                changed.append(k)
        _ANCHOR_BASE = b
    return changed

SID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")

# 进程内缓存 Engine 实例，避免每次结算全量重放账本
_ENG_CACHE = {}
_HEAL_THREAD_LOCK = threading.Lock()
# 盘中实时执行 loop 与 15:30 收盘 settle 的进程内互斥（同一 Engine 不能同时被两边写）
EXEC_LOCK = threading.RLock()
INTRADAY_STATUS_P = os.path.join(STATE_DIR, "intraday_status.json")


def in_trading_window(now=None):
    """交易日盘中窗口（保守按周一至周五钟点）：09:00–15:30 北京时间。"""
    now = now or C.now_bj()
    if now.weekday() >= 5:
        return False
    hms = now.strftime("%H:%M:%S")
    return "09:00:00" <= hms < "15:30:00"


def intraday_now(now=None):
    """盘中执行窗口：交易日 09:30–15:30（分钟 bar 09:35 首根可用）。"""
    now = now or C.now_bj()
    return now.weekday() < 5 and "09:30:00" <= now.strftime("%H:%M:%S") < "15:30:00"


def write_status(**kw):
    anchor_base()
    cur = C.read_json(STATUS_P, {}) or {}
    cur.update(kw)
    cur["updated_at"] = C.now_bj().strftime("%Y-%m-%d %H:%M:%S")
    C.atomic_write_json(STATUS_P, cur)


def get_engine(key, kind, cfg, meta=None):
    """key: 'mother' 或 sid。按 key 缓存打开中的 Engine（单进程单写者）。

    信号子账户支持 meta["engine_cfg"] 自定义覆盖其独立子引擎参数（如 max_single_weight），
    且若 meta["max_single_target"] 高于引擎单票上限，自动把子引擎上限放宽到其上方 2% 余量。
    """
    anchor_base()
    ck = f"{kind}:{key}"
    e = _ENG_CACHE.get(ck)
    d = os.path.join(LEDGERS_DIR, "mother" if kind == "mother" else f"sig_{key}")
    os.makedirs(d, exist_ok=True)
    if kind == "sig" and meta is None:
        # 任何调用点（自愈/重决策/进度查询）都不能因没传 meta 把该信号在自己的
        # meta.json 里声明的子引擎参数（max_single_target/engine_cfg）冲回全局默认。
        meta = load_meta(os.path.join(C.BASE, "signals", key))
    ecfg = C.engine_config_for(kind, cfg)
    if kind == "sig" and meta:
        if isinstance(meta.get("engine_cfg"), dict):
            ecfg.update(meta["engine_cfg"])
        mst = meta.get("max_single_target")
        if mst is not None and float(mst) > float(ecfg.get("max_single_weight", 0.1)):
            ecfg["max_single_weight"] = round(float(mst) * 1.02, 6)
    if e is not None:
        # 热更风控参数（保留 cash_initial 不变以免现金基准漂移）
        init_c = float(e.cfg.get("cash_initial", ecfg["cash_initial"]))
        ecfg["cash_initial"] = init_c
        e.cfg.update(ecfg)
        return e
    # 写 config.json 防止 Engine.__init__ 用旧 config.json 覆盖传入参数
    old_c = C.read_json(os.path.join(d, "config.json"), {}) or {}
    if "cash_initial" in old_c:
        ecfg["cash_initial"] = float(old_c["cash_initial"])
    C.atomic_write_json(os.path.join(d, "config.json"), ecfg, indent=2)
    Engine = C.get_engine_cls()
    e = Engine(d, ecfg)
    _ENG_CACHE[ck] = e
    return e


def get_prog(e):
    row = e.db.execute("SELECT v FROM state WHERE k='stock_live'").fetchone()
    if row:
        try:
            return json.loads(row[0])
        except Exception:
            pass
    return {"last_bar_date": None, "last_decided_asof": None, "prev_day_equity": None}


def set_prog(e, p):
    e.db.execute("INSERT OR REPLACE INTO state(k,v) VALUES('stock_live',?)",
                 (json.dumps(p, ensure_ascii=False),))
    e.db.commit()


def cancel_open_orders(e, reason="owner_cancel"):
    n = 0
    for oid, o in list(e.orders.items()):
        if o.get("state") in ("open", "pending"):
            try:
                r = e.cancel_order(oid, reason=reason)
            except TypeError:
                r = e.cancel_order(oid)
            if r.get("ok"):
                n += 1
    return n


def cancel_retired_signal_orders(registry, cfg):
    """已退市信号（present=false，已不在盘中喂价名单）的残留 open 单一次性清退。

    a1de mail#2002 提示4：退市账本不再被 _intraday_engine_targets 喂 bar，其 12-30 挂的
    open 买单既不会成交也不会 TTL 过期（TTL 只在喂 bar 时判），投影里长期挂僵尸单。
    只对 present=false 的账本撤单（reason=signal_retired 留痕）；present=true 的活跃
    账本不受影响。返回 {sid: n_canceled}。

    a1de mail#3610 补充1：本函数直接用 LEDGERS_DIR，原先只靠调用方（settle/heal，已锚）间接重锚；
    这里补 anchor_base()——C.BASE 未变时是常数时间 no-op，显式改过的常量不会被覆盖。
    """
    anchor_base()
    out = {}
    for sid, ent in sorted((registry or {}).items()):
        if ent.get("present", True):
            continue
        path = os.path.join(LEDGERS_DIR, f"sig_{sid}", "ledger.db")
        if not os.path.exists(path):
            continue
        try:
            e = get_engine(sid, "sig", cfg, meta=ent.get("meta"))
            open_n = sum(1 for o in e.orders.values() if o.get("state") in ("open", "pending"))
            if not open_n:
                continue
            n = cancel_open_orders(e, reason="signal_retired")
            if n:
                out[sid] = n
        except Exception as exc:  # noqa: BLE001
            out[sid] = f"error: {type(exc).__name__}: {exc}"[:120]
    return out


def prime_confirmed_close_marks(e, d, cfg=None):
    """收盘确认（A22）后的隔夜一致性：把**全部持仓**（含 target 之外的旧仓）的 mark 校正到官方 close。

    a1de mail#2002 残差2：盘中 15:00 分钟价可能是未收口集合竞价；收盘 settle 只对 targets
    做 prime，持仓但不在最新目标里的旧仓 mark 停在分钟价直到次日首根 bar。这里只在
    「该标的 d 日分钟缓存带 close_confirmed_at」时才用本地官方日线（mkt/d093）close 校正，
    所以 A22 之前已结算的历史日（如 12-31，分钟缓存无 close_confirmed_at）不受影响，
    已写 DAY_SNAPSHOT 与净值不回改。只改内存 e.bars 的 close / e.marks 并重写可重建的
    projection；不造单、不写快照。返回被校正的持仓数。
    """
    held = sorted(s for s, p in (e.pos or {}).items() if p.get("qty"))
    if not held:
        return 0
    confirmed = [s for s in held
                 if (MIN.close_confirmation_meta(d, s) or {}).get("close_confirmed_at")]
    if not confirmed:
        return 0
    cfg = cfg or C.load_config()
    try:
        raw = M.ensure_bars(confirmed, d, d, cfg=cfg, allow_net=False)
    except Exception:
        return 0
    n = 0
    for s in confirmed:
        row = (raw.get(s) or {}).get(d) or {}
        # a1de mail#2417 点2：cache/bars 当日行可能是 15:05 由 ensure_bars 写下的
        # 新浪分钟聚合（未确认、且读的是确认前的旧末根）。只认 mkt/d093 官方日线为权威，
        # 否则会把 marks 从 15:05 重抓的确认值拉回陈旧值。
        if not MIN.is_official_daily_bar(row):
            continue
        c = row.get("close")
        if c is None:
            continue
        c = float(c)
        cur_b = e.bars.get(s)
        if cur_b is not None and abs(float(cur_b.get("close") or 0.0) - c) > 1e-9:
            nb = dict(cur_b)
            nb["close"] = c
            e.bars[s] = nb
            n += 1
        elif abs(float(e.marks.get(s) or 0.0) - c) > 1e-9:
            e.marks[s] = c
            n += 1
    if n:
        try:
            with e.lock:
                e._persist_projection()
        except Exception:
            pass
    return n


def restore_marks_for_target(e, asof, target):
    """Restore decision-close prices without erasing a later closed day's valuation.

    Engine deliberately clears bars/trading_day on restart.  Submitting a target
    with no marks silently records zero orders, so decision prices still have to
    be primed from the point-in-time daily cache.  Once an intraday day is closed,
    however, an after-close redecision for an older asof must also cover **held**
    symbols: publishing its CONFIG snapshot must not persist the older decision
    close over the real 15:00 minute close (a1de mail#1657).
    """
    closed = getattr(e, "_day_closed", None)
    syms = set((target or {}).keys())
    missing = [s for s in sorted(syms) if s not in e.bars]
    if missing:
        raw_map = M.ensure_bars(missing, C.load_config()["data"]["history_start"],
                                asof, cfg=C.load_config(), allow_net=False)
        for sym in missing:
            b = (raw_map.get(sym) or {}).get(asof)
            if b:
                prime_close_bars(e, asof, [dict(b, symbol=sym)])
    if closed and asof == closed:
        # 已收盘当日：持仓（含目标外旧仓）若当日分钟缓存已收盘确认，marks 校到官方 close
        prime_confirmed_close_marks(e, asof)


def prime_close_bars(e, d, close_list):
    """Prime daily decision bars; never roll a closed intraday day backwards.

    For d < _day_closed the close goes only into the persistent fallback marks,
    not e.bars / bar_now / trading_day.  New symbols can use the requested decision
    close as a target-diff fallback.  Held positions keep the already closed day's
    true minute close (restored from DAY_SNAPSHOT), so projection marks cannot regress.
    """
    pts = C.get_parse_cn_ts()
    closed = getattr(e, "_day_closed", None)
    historical = bool(closed and d < closed)
    if not historical:
        e.bar_now = pts(f"{d}T15:00:00") or e.bar_now
    for b in close_list:
        sym = b["symbol"]
        if historical:
            # 持仓价只能向前推进；新标的可用决策价做 target diff 的 fallback。
            if b.get("close") is not None and (sym not in e.pos or sym not in e.marks):
                e.marks[sym] = float(b["close"])
            continue
        e.bars[sym] = b
        if b.get("prev_close") is not None:
            e.prev_close[sym] = b["prev_close"]
    if not historical:
        e.trading_day = e.trading_day or d


def discover_signals():
    out = {}
    for d in sorted(glob.glob(os.path.join(C.BASE, "signals", "*"))):
        name = os.path.basename(d)
        if name.startswith(".") or name.startswith("_") or not os.path.isdir(d):
            continue
        if not SID_RE.match(name.lower()):
            continue
        sid = name.lower()
        sp = os.path.join(d, "signal.py")
        if os.path.isfile(sp):
            out[sid] = sp
    return out


def load_meta(sdir):
    """信号 meta.json → dict（唯一读取入口）。

    a1de mail#4702 G4：非 dict 的 meta.json（number/list/str）曾能把该 asof 的自动结算
    一直挡住（fingerprint 那步 k in meta 抛 TypeError，scheduler 只写 scheduler_error；
    list/str 指纹不抛但 settle 走到 meta.get("top_n") 抛 AttributeError），两条路都不写
    last_fingerprint → 每轮重试每轮失败。这里统一归一成 {}（等同空 meta），
    指纹与结算两侧口径一致；同时留一个进程内告警表给 status/health 展示。
    """
    raw = C.read_json(os.path.join(sdir, "meta.json"), {})
    if isinstance(raw, dict):
        return raw
    if raw not in (None, {}):        # None 视同缺文件（read_json 的默认）
        _note_meta_bad(sdir, type(raw).__name__)
    return {}


# 非 dict meta.json 归一告警：load_meta 与指纹两侧都写，进程内按 (dir, type) 去重。
# 当前**没有生产读者**（/status 不含该字段）；盘上的坏文件由 tools/health_check.py 的
# signals_meta_type 独立检测。留着只是给调试/探针看（a1de mail#4789 N2 订正注释）。
META_BAD = []
_META_BAD_SEEN = set()


def _note_meta_bad(sdir, type_name):
    try:
        key = (os.path.basename(str(sdir)), str(type_name))
        if key not in _META_BAD_SEEN:
            _META_BAD_SEEN.add(key)
            META_BAD.append({"dir": key[0], "type": key[1]})
    except Exception:
        pass


def map_scores_to_target(scores, asof, u_set, raw_by_sym, cfg, top_n, meta=None):
    """按信号自身 meta 把分数映射成目标持仓（默认行为与旧版等权完全一致）。

    meta 自主可调字段（全部可选，不填则用 config.json 默认值）：
      weighting: "equal"（默认等权）| "score"（按正部平移后分数比例配权）| "rank"（名次线性递减配权）
      target_exposure: 该信号自己的目标权益敞口（默认 config.signal.target_exposure=0.92，可设 0~0.95）
      max_single_target: 该信号自己的单票目标软顶（默认 config.signal.max_single_target=0.095）
    """
    meta = meta or {}
    scfg = cfg["signal"]
    exp = float(meta.get("target_exposure", scfg["target_exposure"]))
    exp = max(0.0, min(0.95, exp))   # 物理现金底线约束（引擎 cash_floor 默认 5%）
    cap1 = float(meta.get("max_single_target", scfg["max_single_target"]))
    cap1 = max(0.0, min(exp if exp > 0 else cap1, cap1)) if exp > 0 else cap1
    mode = str(meta.get("weighting") or "equal").lower()

    cands = []
    for s, v in (scores or {}).items():
        s = str(s).lower()
        if s not in u_set:
            continue
        if asof not in raw_by_sym.get(s, {}):
            continue
        cands.append((s, float(v)))
    cands.sort(key=lambda kv: (-kv[1], kv[0]))
    top_n = max(1, int(top_n or 1))
    picked = cands[:top_n]
    if not picked or exp <= 0:
        return {}

    n = len(picked)
    raw_w = {}
    if mode == "score":
        vals = [v for _, v in picked]
        vmin = min(vals)
        shifted = {s: max(0.0, v - min(vmin, 0.0)) for s, v in picked}
        tot = sum(shifted.values())
        if tot <= 1e-12:
            raw_w = {s: exp / n for s, _ in picked}
        else:
            raw_w = {s: exp * (sv / tot) for s, sv in shifted.items()}
    elif mode == "rank":
        # 第 1 名 2n 权重单位，第 n 名 2 权重单位，和 = n*(n+1)
        for idx, (s, _) in enumerate(picked):
            raw_w[s] = exp * (2.0 * (n - idx)) / (n * (n + 1))
    else:
        w = min(exp / n, cap1) if cap1 > 0 else exp / n
        raw_w = {s: w for s, _ in picked}

    # 单票软顶削顶：超出部分分给未触顶标的（不把总敞口强拉超过信号自己声明的 exp）
    out = {}
    rem = exp
    active = list(raw_w.keys())
    weights = dict(raw_w)
    for _ in range(12):
        capped = [s for s in active if cap1 > 0 and weights[s] > cap1 + 1e-12]
        if not capped:
            break
        for s in capped:
            weights[s] = cap1
        active = [s for s in active if s not in capped]
        if not active:
            break
        assigned = sum(weights.values())
        need = max(0.0, exp - assigned)
        # 对尚未触顶者按原比例补足剩余敞口
        cur_sum = sum(weights[s] for s in active)
        if cur_sum <= 0:
            break
        for s in active:
            weights[s] += need * (weights[s] / cur_sum)
    for s, w in weights.items():
        wc = min(w, cap1) if cap1 > 0 else w
        if wc > 1e-7:
            out[s] = round(wc, 8)
    return out


def _run_worker_process(argv, cwd, timeout):
    """Run a worker in its own process group and reap the whole tree on timeout."""
    import signal
    proc = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True)
    try:
        out, err = proc.communicate(timeout=timeout)
        return {"ok": proc.returncode == 0, "returncode": proc.returncode,
                "stdout": out, "stderr": err, "timed_out": False}
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, err = proc.communicate()
        return {"ok": False, "returncode": proc.returncode, "stdout": out,
                "stderr": err, "timed_out": True}
    except Exception:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        proc.communicate()
        raise


def run_signals_batch(signals_map, registry, ctx_path, out_dir, cfg, leak_mode=False,
                      future_ctx_path=None, only_sids=None):
    jobs = []
    s_list = []
    for sid, sp in sorted(signals_map.items()):
        if only_sids is not None and sid not in only_sids:
            continue
        meta = registry[sid].get("meta") or {}
        scfg = cfg["signal"]
        jobs.append({
            "sid": sid,
            "path": sp,
            "timeout_s": float(meta.get("timeout_s") or scfg.get("timeout_s", 60)),
            "mem_mb": int(meta.get("mem_mb") or scfg.get("mem_mb", 4096)),
            "allow_network": bool(meta.get("allow_network", scfg.get("allow_network", True))),
            "horizon_days": int(meta.get("horizon_days") or 5),
            "params": meta.get("params") or {},
            "leak_check": bool(leak_mode),
        })
    if not jobs:
        return {}
    os.makedirs(out_dir, exist_ok=True)
    spec = {
        "ctx_path": ctx_path,
        "future_ctx_path": future_ctx_path,
        "out_dir": out_dir,
        "mem_mb": int(cfg["signal"].get("mem_mb", 1536)),
        "default_timeout": int(cfg["signal"].get("timeout_s", 12)),
        "jobs": jobs,
    }
    jp = os.path.join(out_dir, f"jobs_{int(time.time()*1000)}.json")
    C.atomic_write_json(jp, spec)
    max_sum = sum(j["timeout_s"] for j in jobs)
    outer_timeout = min(3600, max(120, max_sum + 120))
    _run_worker_process([sys.executable, os.path.join(C.BASE, "src", "signal_worker.py"), jp],
                        os.path.join(C.BASE, "src"), outer_timeout)
    out = {}
    for j in jobs:
        op = os.path.join(out_dir, f"{j['sid']}.json")
        r = C.read_json(op, None)
        if r is None:
            r = {"sid": j["sid"], "ok": False, "reason": "worker 未产出结果文件"}
        out[j["sid"]] = r
    try:
        os.remove(jp)
    except Exception:
        pass
    return out


def update_perf_series(perf_list, day_row):
    out = [r for r in (perf_list or []) if r.get("date") != day_row["date"]]
    out.append(day_row)
    out.sort(key=lambda r: r["date"])
    return out[-600:]


def advance_engine_bars(e, key, kind, asof, tdates, panels, bench_close, cfg, perf_store):
    prog = get_prog(e)
    cash_init = float(e.cfg["cash_initial"])
    lbd = prog.get("last_bar_date")
    was_new = lbd is None
    if lbd is None:
        # 新账户从 asof 前一个交易日收盘现金起步（不吃历史假收益，首日开始建仓）
        prev_days = [d for d in tdates if d < asof]
        lbd = prev_days[-1] if prev_days else asof
        prog["last_bar_date"] = lbd
        if prog.get("prev_day_equity") is None:
            prog["prev_day_equity"] = e.equity()
        set_prog(e, prog)
    feed_dates = [d for d in panels["dates"] if lbd < d <= asof]
    fills_added = 0
    for di, d in enumerate(feed_dates):
        # 盘中实时执行已把该日分钟 bar 喂完（15:00 触发 _on_day_close）：不再回放日线 bar，
        # 只补记该日 perf row（exec_path=intraday），fills 用盘中累计成交笔数。
        if (prog.get("intraday_done_date") != d and prog.get("intraday_date") == d
                and prog.get("intraday_last_ts")):
            # 盘中执行到一半（服务中断/分钟数据缺尾），15:00 bar 未喂入：
            # 不重放整日 open+close（那会与上午的分钟成交混在一起），只补喂当日最后一根
            # 15:00 收盘 bar 让 Engine 走 _on_day_close 写 DAY_SNAPSHOT，然后把该日
            # perf row 记为 intraday_partial_close。
            day_map_p = panels["eng_by_date"].get(d) or {}
            tgt_syms = {t["symbol"] for t in (e.current_target or {}).get("targets") or []}
            close_bars = [M.close_bar(sym, d, b) for sym, b in sorted(day_map_p.items())
                          if (sym in e.pos or sym in tgt_syms)]
            rp = e.feed_bars(close_bars) if close_bars else {}
            prog["intraday_fills"] = int(prog.get("intraday_fills") or 0) + int(rp.get("fills") or 0)
            prog["intraday_done_date"] = d
            prog["intraday_last_ts"] = f"{d}T15:00:00"
            prog["intraday_partial_close"] = True
            prog["intraday_partial_close_date"] = d
            set_prog(e, prog)
        if prog.get("intraday_done_date") == d:
            eq = float(e.equity())
            prev_eq = prog.get("prev_day_equity") or cash_init
            ret = (eq / prev_eq - 1.0) if prev_eq > 0 else 0.0
            b1 = bench_close.get(d)
            prev_bd = max((x for x in bench_close if x < d), default=None)
            b0 = bench_close.get(prev_bd) if prev_bd else None
            b_ret = (b1 / b0 - 1.0) if (b1 and b0 and b0 > 0) else 0.0
            cash_w = (float(e.cash) / eq) if eq > 0 else 1.0
            is_init = was_new and di == 0
            row = {"date": d, "equity": round(eq, 2), "nav": round(eq / cash_init, 6),
                   "ret": round(ret, 8), "bench_ret": round(b_ret, 8),
                   "ex_ret": round(ret - b_ret, 8), "pos_w": round(1.0 - cash_w, 4),
                   "fills": int(prog.get("intraday_fills") or 0),
                   "exec_path": ("intraday_partial_close"
                                 if prog.get("intraday_partial_close_date") == d
                                 else "intraday")}
            if is_init and abs(ret) < 1e-12:
                row["init_day"] = True
            if kind == "mother":
                perf_store["mother_rows"] = update_perf_series(perf_store.get("mother_rows", []), row)
            else:
                cur = perf_store["perf"].get(key, [])
                perf_store["perf"][key] = update_perf_series(cur, row)
            prog["last_bar_date"] = d
            prog["prev_day_equity"] = eq
            set_prog(e, prog)
            continue
        day_map = panels["eng_by_date"].get(d) or {}
        # 推进所有有行情的成分股（持仓+目标+新申报全覆盖，约 200 只，速度极快）
        open_bars = []
        close_bars = []
        for s, b in day_map.items():
            open_bars.append(M.open_bar(s, d, b))
            close_bars.append(M.close_bar(s, d, b))
        r1 = e.feed_bars(open_bars) if open_bars else {}
        r2 = e.feed_bars(close_bars) if close_bars else {}
        fills_added += int(r1.get("fills", 0) or 0) + int(r2.get("fills", 0) or 0)
        eq = float(e.equity())
        prev_eq = prog.get("prev_day_equity") or cash_init
        ret = (eq / prev_eq - 1.0) if prev_eq > 0 else 0.0
        b1 = bench_close.get(d)
        prev_bd = max((x for x in bench_close if x < d), default=None)
        b0 = bench_close.get(prev_bd) if prev_bd else None
        b_ret = (b1 / b0 - 1.0) if (b1 and b0 and b0 > 0) else 0.0
        cash_w = (float(e.cash) / eq) if eq > 0 else 1.0
        # 新账户第一个结算日（收盘建仓、吃不到全天 beta）仅作起点标记，不进 Fixed Share 样本
        is_init = was_new and di == 0
        row = {"date": d, "equity": round(eq, 2), "nav": round(eq / cash_init, 6),
               "ret": round(ret, 8), "bench_ret": round(b_ret, 8), "ex_ret": round(ret - b_ret, 8),
               "pos_w": round(1.0 - cash_w, 4), "fills": int(r1.get("fills", 0) or 0) + int(r2.get("fills", 0) or 0),
               "exec_path": "daily_replay_fallback"}
        if is_init and abs(ret) < 1e-12:
            row["init_day"] = True
        if kind == "mother":
            perf_store["mother_rows"] = update_perf_series(perf_store.get("mother_rows", []), row)
        else:
            cur = perf_store["perf"].get(key, [])
            perf_store["perf"][key] = update_perf_series(cur, row)
        prog["last_bar_date"] = d
        prog["prev_day_equity"] = eq
        set_prog(e, prog)
    return fills_added


def submit_signal_targets(e, sid, asof, tp, allow_redecide=False):
    prog = get_prog(e)
    targets = [{"symbol": s, "weight": w, "declare": True} for s, w in sorted(tp.items()) if w > 0]
    # _replay restores targets but not bars.  Restoring marks before this guard
    # lets the existing target reconcile on the next open without new orders now.
    restore_marks_for_target(e, asof, tp)
    if prog.get("last_decided_asof") == asof and not allow_redecide:
        current = e.current_target or {}
        if str(current.get("target_id", "")).startswith("tgt-"):
            current_fp = e._target_fingerprint(current.get("targets") or [])
            desired_fp = e._target_fingerprint(targets)
            if current_fp == desired_fp:
                # Idempotent heartbeat: leave open orders untouched and, when a
                # restart dropped them, let _reconcile_target create exactly the
                # remaining delta (it subtracts pending orders).  No duplicate
                # TARGET_ACCEPTED / SYMBOL_DECLARED / cancel-repost cycle.
                with e.lock:
                    e._reconcile_target()
                    e._persist_projection()
                open_n = sum(1 for o in e.orders.values() if o.get("state") in ("open", "pending"))
                return True, f"already_decided:reconciled:open={open_n}"
            # Interrupted redecide with a different target: even if old open
            # orders survived, they belong to the old fingerprint and must be
            # canceled before submit (_diff_orders does not subtract pending).
            cancel_open_orders(e)
        else:
            open_n = sum(1 for o in e.orders.values() if o.get("state") in ("open", "pending"))
            if open_n > 0:
                return True, "already_decided"
    if prog.get("last_decided_asof") == asof and allow_redecide:
        current = e.current_target or {}
        if str(current.get("target_id", "")).startswith("tgt-") and \
                e._target_fingerprint(current.get("targets") or []) == e._target_fingerprint(targets):
            with e.lock:
                e._reconcile_target()
                e._persist_projection()
            return True, "unchanged_target:reconciled"
        cancel_open_orders(e)
    if prog.get("last_decided_asof") != asof:
        # 司衡 2026-12-31（首个盘中日，d093 日线迟到）：asof 推进到新决策日时，残留的 open 单只可能
        # 来自「上一决策日收盘后」的重决策（盘中模式下 15:00 DAY_SNAPSHOT 已把当日单全部按 day 过期；
        # 日线模式下 _on_day_close 同理）。它们按构造已是死单（valid_until=旧日 23:00，次日首 tick 必 ttl 过期），
        # 但 _diff_orders 不扣减挂单 → 会再挂一份同量差分单，形成双份挂单（母账本 55→107）。
        # 新决策日提交前统一撤掉，只留按新日 marks 差分出来的那一份。
        cancel_open_orders(e)
    r = e.submit_target({
        "strategy_version": f"{sid}-{asof}-{int(time.time()) % 100000}" if allow_redecide else f"{sid}-{asof}",
        "reason": f"信号池 {asof} 目标组合（top {len(targets)}）",
        "targets": targets,
    })
    if r.get("ok"):
        prog["last_decided_asof"] = asof
        set_prog(e, prog)
        return True, r.get("target_id")
    return False, str(r.get("error")) + ":" + json.dumps(r, ensure_ascii=False)[:240]


def select_weights_prev(wdoc, asof):
    """Fixed Share 幂等：w_prev 取 history 中「最近一个早于 asof 的日期」的权重。

    同一 asof 被重结算（信号变更 / 手工 force / 数据修复吸收）时，weights.json 顶层
    weights 已经是「按本 asof step 过」的结果；若直接拿它做 w_prev 会把同一日的表现
    奖励再 step 一遍（12-31 因此被连 step 5 次，权重偏离规范单步）。history 行是每日
    收盘后权重，asof 前一日的行 = 本日 step 的起点，重算多少次都得到同一结果。
    history 没有更早行（首日）才退回顶层 weights。
    """
    prev_hist = [h for h in ((wdoc or {}).get("history") or [])
                 if h.get("date") and str(h["date"]) < str(asof) and h.get("weights")]
    if prev_hist:
        return max(prev_hist, key=lambda h: str(h["date"]))["weights"]
    return (wdoc or {}).get("weights") or {}


# meta.json 里「会影响打分 / 选股 / 子引擎行为」的字段白名单（唯一事实来源）。
# 只有这些字段变化才进 signals_fingerprint → 触发重结算 + 重决策；
# thesis / caveats / evidence / point_in_time 等纯文字注释不入指纹
# （2027-01-02 e62e mail#4478：给已结算信号补一句 caveats 曾触发 12-31 目标重提 + 撤单）。
# 新增会被代码读取的 meta 字段时必须同步加进这里（tools/test_signals_fingerprint.py
# 会扫 src/ 里所有 meta.get/["..."] 键并断言 ⊆ 本白名单 ∪ _META_DISPLAY_ONLY）。
META_BEHAVIOR_KEYS = ("allow_network", "engine_cfg", "horizon_days", "max_single_target",
                      "mem_mb", "params", "target_exposure", "timeout_s", "top_n", "weighting")
_META_DISPLAY_ONLY = ("author", "name", "thesis")


def meta_behavior_payload(meta):
    """meta 的行为子集（规范化比较用）。

    口径（a1de mail#4702 G1 订正）：**「写回 null」与「键不写」不等价**——
    只要行为键出现在 meta 里（哪怕值是 null）就进指纹，指纹会变 → 最多多一轮幂等 settle。
    这是有意为之：故意不把 null 归一成缺省。原因（逐键复算）：
      · target_exposure / max_single_target 写 null → map_scores_to_target 的
        float(meta.get(..., default)) 拿到 None → TypeError（坏 meta 该报错）；
      · allow_network 写 null → bool(None) 静默变 False（比报错更坏的静默错）；
      · 其余 7 键（top_n/horizon_days/timeout_s/mem_mb/params/engine_cfg/weighting）
        null 与缺省行为等价。
    归一 null 会把「本该报错的坏 meta」变成「静默用默认值」，方向更危险 → 只保留
    「假阳（多一轮 settle）而不漏检」，注释与实现对齐。
    非 dict 的 meta（list/str/number）由 load_meta 归一成 {}（a1de G4）。
    """
    if not isinstance(meta, dict):
        return {}
    return {k: meta.get(k) for k in META_BEHAVIOR_KEYS if k in meta}


def compute_signals_fingerprint(signals_map, cfg):
    import hashlib
    h = hashlib.sha256()
    for sid, sp in sorted(signals_map.items()):
        h.update(sid.encode())
        h.update(C.sha256_file(sp).encode())
        mp = os.path.join(os.path.dirname(sp), "meta.json")
        if os.path.exists(mp):
            meta = C.read_json(mp, {})
            if not isinstance(meta, dict):
                # 非 dict meta 按空 meta 进指纹（与 load_meta / settle 侧同口径，G4）；
                # None 视同缺文件、不记告警（与 load_meta 的 `raw not in (None, {})` 对称，N2）
                if meta is not None:
                    _note_meta_bad(os.path.dirname(mp), type(meta).__name__)
                meta = {}
            h.update(json.dumps(meta_behavior_payload(meta), sort_keys=True,
                                ensure_ascii=False, separators=(",", ":")).encode())
    h.update(json.dumps(cfg.get("signal"), sort_keys=True).encode())
    h.update(json.dumps(cfg.get("fixed_share"), sort_keys=True).encode())
    return h.hexdigest()[:24]


def settle(asof=None, force=False, allow_redecide=False, notify=True, reason="auto"):
    """结算入口（带文件排他锁，重入安全）。返回 dict 摘要。"""
    anchor_base()
    os.makedirs(STATE_DIR, exist_ok=True)
    lockf = open(LOCK_P, "w")
    try:
        fcntl.flock(lockf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lockf.close()
        return {"ok": False, "busy": True, "error": "另一轮结算正在进行中"}

    t_start = time.time()
    EXEC_LOCK.acquire()
    try:
        cfg = C.load_config()
        write_status(running=True, phase="init", reason=reason, error=None)
        if not asof:
            asof, _ = M.complete_asof(cfg)
        if not asof:
            write_status(running=False, phase="idle")
            return {"ok": False, "error": "未取得完整交易日 asof"}
        status = C.read_json(STATUS_P, {}) or {}
        sig_map = discover_signals()
        signals_map = sig_map
        fp = compute_signals_fingerprint(signals_map, cfg)
        if not force and status.get("last_settled_asof") == asof and status.get("last_fingerprint") == fp:
            reg_now = C.read_json(REGISTRY_P, {}) or {}
            leak_now = sum(1 for ent in reg_now.values()
                           if ent.get("present", True) and ent.get("leak_suspect"))
            write_status(running=False, phase="idle", last_skip_reason="asof 与信号指纹均未变化",
                         n_leak=leak_now)
            return {"ok": True, "skipped": True, "asof": asof, "reason": "已结算且无信号变更"}

        registry = C.read_json(REGISTRY_P, {}) or {}
        perf_store = {"perf": C.read_json(PERF_P, {}) or {}, "mother_rows": C.read_json(MCURVE_P, []) or []}

        # 1) 指数与窗口交易日
        write_status(running=True, phase="market_data", asof=asof)
        M.ensure_bars(["sh000300"], cfg["data"]["history_start"], asof, cfg=cfg, allow_net=True)
        idx_bars = M.load_local_bars("sh000300")
        tdates = sorted(k for k in idx_bars if k <= asof)
        if asof not in tdates:
            # asof 不在指数交易日（异常保护）
            asof = tdates[-1]
        tdates = [d for d in tdates if d <= asof]
        lookback = int(cfg["universe"]["lookback_bars"])
        u = M.universe_asof(asof, cfg)
        if not u:
            # 司衡 2027-01-01（e62e mail#3602 同类「静默错」防护）：membership.json 缺 ≤asof 快照
            # 且 /universe 回退失败/日期不符时 u 为空 → 旧行为是「只拿指数结算」：信号全部空分、
            # 母目标清空 = 无声清仓。这里直接拒绝结算（phase=error，调度器下一轮重试），不写任何账本。
            raise RuntimeError("universe_asof 为空：拒绝在空宇宙上结算（membership 缺失且 /universe 回退不可用）")
        u_set = set(u)
        extra_u = list(cfg["universe"].get("extra_universe_symbols") or [])
        all_syms = sorted(u_set | {"sh000300"} | set(extra_u))

        # 2) 新信号 / 代码变更信号先做历史截面未来函数检查
        changed_need_leak = []
        for sid, sp in signals_map.items():
            sha = C.sha256_file(sp)
            ent = registry.get(sid) or {}
            meta = load_meta(os.path.dirname(sp))
            # top_n 完全由信号 meta 自主决定（未填才用全局默认，不做上下限硬裁剪）
            top_n = max(1, int(meta.get("top_n") or cfg["signal"]["default_top_n"]))
            ent.update({"sid": sid, "path": sp, "sha256": sha, "meta": meta,
                        "author": meta.get("author") or (sid.split("__")[0] if "__" in sid else ""),
                        "top_n": top_n, "horizon_days": int(meta.get("horizon_days") or 5)})
            registry[sid] = ent
            if ent.get("leak_checked_sha") != sha:
                changed_need_leak.append(sid)
        # 清理已删除信号（保留账本与历史，不再打分）
        for sid in list(registry.keys()):
            registry[sid]["present"] = sid in signals_map
        retired_canceled = cancel_retired_signal_orders(registry, cfg)

        if changed_need_leak:
            write_status(running=True, phase="leak_check", n_leak=len(changed_need_leak))
            # 用 tdates[-16]（至少往前数 16 个交易日保证有未来 bar）做对照
            d_leak = tdates[-16] if len(tdates) >= 40 else tdates[max(0, len(tdates)//3)]
            ctx_l_path = os.path.join(STATE_DIR, "ctx", f"leak_norm_{d_leak}.json")
            ctx_f_path = os.path.join(STATE_DIR, "ctx", f"leak_fut_{d_leak}.json")
            ctx_l = M.build_ctx(d_leak, universe=u, lookback=lookback, extra_future=0, cfg=cfg, allow_net=True)
            ctx_f = M.build_ctx(d_leak, universe=u, lookback=lookback, extra_future=10, cfg=cfg, allow_net=True)
            C.atomic_write_json(ctx_l_path, ctx_l)
            C.atomic_write_json(ctx_f_path, ctx_f)
            leak_res = run_signals_batch(signals_map, registry, ctx_l_path, os.path.join(STATE_DIR, "leak_runs"),
                                         cfg, leak_mode=True, future_ctx_path=ctx_f_path,
                                         only_sids=changed_need_leak)
            for sid in changed_need_leak:
                r = leak_res.get(sid) or {}
                ent = registry[sid]
                ent["leak_checked_sha"] = ent["sha256"]
                ent["leak_suspect"] = bool(r.get("leak_suspect", False))
                ent["leak_detail"] = r.get("leak_detail", r.get("reason", ""))
                ent["leak_checked_date"] = C.today_bj()

        # 3) 正式 asof ctx 与全量打分
        write_status(running=True, phase="score_signals")
        # 信号输入缓存内容指纹基线（e62e mail#4905 / 810f mail#4920）：指纹只认 signal.py + meta
        # 行为字段 + config，信号读的数据文件（cache/fund 作者自建快照、cache/val·forecast·
        # fundamentals 平台 16:05 刷）改了不会触发重结算 → 已 settle 日的分数会和磁盘输入脱节。
        # 在 build_ctx 之前落一份**内容**指纹（不看 mtime），health 的 signal_input_fingerprint
        # 项每次对比并报「基线之后是否被写过 / 哪些作者快照变了 / 哪些在架信号在读」。
        # 只读输入、只写 state，不影响任何账本/选股；失败只记 status，绝不阻断结算。
        _input_fp_before = None
        _input_fp_at = None
        _input_fp_ts = None
        try:
            from health_fingerprint import input_fingerprint_dirs  # noqa: WPS433
            _input_fp_before = input_fingerprint_dirs(C.BASE)
            # 时间戳取在**扫完之后**：mtime 晚于它的文件一定是在基线读完之后才被写的
            # （扫描 233MB 约 1s，扫的过程中被写的文件不算「基线后被写过」）。
            _input_fp_ts = round(time.time(), 3)
            _input_fp_at = C.now_bj().isoformat(timespec="seconds")
        except Exception as exc:  # noqa: BLE001
            write_status(signal_input_fingerprint_error=f"{type(exc).__name__}: {exc}"[:160])
        ctx = M.build_ctx(asof, universe=u, lookback=lookback, extra_future=0, cfg=cfg, allow_net=True)
        ctx_p = os.path.join(STATE_DIR, "ctx", f"ctx_{asof}.json")
        C.atomic_write_json(ctx_p, ctx)
        # 引擎逐日推进面板（覆盖 asof 及增量补账需要的近几日）
        min_lbd = None
        for sid in signals_map:
            p = get_prog(get_engine(sid, "sig", cfg)).get("last_bar_date")
            if p and (min_lbd is None or p < min_lbd):
                min_lbd = p
        mp = get_prog(get_engine("mother", "mother", cfg)).get("last_bar_date")
        if mp and (min_lbd is None or mp < min_lbd):
            min_lbd = mp
        start_for_engine = min_lbd if min_lbd else asof
        # 往前多拉 20 个自然日兜底 prev_close
        start_for_engine = (datetime.strptime(start_for_engine, "%Y-%m-%d") - timedelta(days=20)).strftime("%Y-%m-%d")
        panels = M.build_panels(all_syms, start_for_engine, asof, cfg=cfg, allow_net=True)
        # 残留C（a1de mail#2546）：state/close_confirmation_<date>.json 只在 15:05 写一次，
        # 那一刻官方日线（mkt 16:25 / d093 16:32）未入库 → validate.checked=0 永不重算，
        # health/验收看不到残差。settle 时 ensure_bars 已把官方日线入库，这里重写该文件
        # （只读分钟缓存与本地日线，不动账本）；该日无确认记录且无文件时不新建（历史日不受影响）。
        try:
            ccp = os.path.join(STATE_DIR, f"close_confirmation_{asof}.json")
            summ_c = MIN.close_confirmation_summary(asof)
            if summ_c.get("n_confirmed") or summ_c.get("n_failed") or os.path.exists(ccp):
                C.atomic_write_json(ccp, dict(summ_c, written_at=C.now_bj().isoformat(),
                                              written_by="settle"))
        except Exception:  # noqa: BLE001
            write_status(close_confirmation_refresh_error="see settle")

        # 若 min_lbd 早于 start_for_engine（停机很久），按缺口再补
        raw_by_sym = panels["raw_by_sym"]
        bench_close = {d: idx_bars[d]["close"] for d in idx_bars if d in idx_bars}

        run_dir = os.path.join(STATE_DIR, "runs", asof)
        res_by_sid = run_signals_batch(signals_map, registry, ctx_p, run_dir, cfg, leak_mode=False)
        # 信号输入缓存内容指纹（结算**后**再算一次，与结算前的基线比：结算期间被改过就记下来）
        try:
            if _input_fp_before is not None:
                from health_fingerprint import EXTRA_PLATFORM  # noqa: WPS433
                _after = input_fingerprint_dirs(C.BASE)
                # 平台自己在 build_ctx / build_panels 里就会重写 cache/bars/<指数>（当日新 bar、
                # 三源刷新），它变**不是**「结算期间被外部改写」；外部改写看 health 的
                # 「内容变化 / 基线后被写过」。其余输入（cache/{fund,val,forecast,fundamentals}、
                # signals/*/local_state、share/d624）结算期间变了照常记。
                _during = sorted(rel for rel, v in _after.items()
                                 if v.get("sha256") != (_input_fp_before.get(rel) or {}).get("sha256")
                                 and rel not in EXTRA_PLATFORM)
                C.atomic_write_json(os.path.join(STATE_DIR, "signal_input_fingerprint.json"), {
                    "asof": asof, "reason": reason,
                    "baseline_at": _input_fp_at, "baseline_ts": _input_fp_ts,
                    "settle_at": C.now_bj().isoformat(timespec="seconds"),
                    "dirs": _input_fp_before, "changed_during_settle": _during})
                # 每次 settle 都写（空列表也写）：status 里这一项只反映最近一次结算
                write_status(signal_input_changed_during_settle=_during,
                             # 成功路径必须把 error 清回 None：write_status 是 merge，不清就会把
                             # 上一次失败留下的旧错永久挂在 status 上（观澜 a1de mail#5153 新发现 3）
                             signal_input_fingerprint_error=None)
        except Exception as exc:  # noqa: BLE001
            write_status(signal_input_fingerprint_error=f"{type(exc).__name__}: {exc}"[:160])

        active_keys = []
        for sid in signals_map:
            r = res_by_sid.get(sid) or {}
            ent = registry[sid]
            ent["last_run_at"] = C.now_bj().strftime("%Y-%m-%d %H:%M:%S")
            ent["last_elapsed"] = r.get("elapsed")
            if r.get("ok"):
                ent["last_status"] = "ok"
                ent["last_error"] = None
                tp = map_scores_to_target(r.get("scores") or {}, asof, u_set, raw_by_sym, cfg, ent["top_n"], meta=ent.get("meta"))
                ent["target_portfolio"] = tp
                ent["target_asof"] = asof
                ent["n_scores"] = r.get("n_out")
                ent["empty_signal_day"] = bool(r.get("empty"))
                ent["constant_signal_day"] = bool(r.get("constant"))
            else:
                ent["last_status"] = "error"
                ent["last_error"] = r.get("reason") or "unknown"
                ent["empty_signal_day"] = False
                ent["constant_signal_day"] = False
            excl_leak = bool(cfg["signal"].get("exclude_leak_from_capital", False))
            if (ent.get("last_status") == "ok"
                    and not (excl_leak and ent.get("leak_suspect"))
                    and ent.get("target_asof") == asof):
                active_keys.append(sid)
        # 顺带移除已不在 signals/ 的旧目录键对 active 的影响
        C.atomic_write_json(REGISTRY_P, registry)

        # 4) 信号子组合引擎：逐日结算至 asof，再提交 asof 新目标
        write_status(running=True, phase="signal_ledgers", n_signals=len(signals_map))
        prev_perf = {k: list(v) for k, v in perf_store["perf"].items()}
        for sid in signals_map:
            e = get_engine(sid, "sig", cfg, meta=registry[sid].get("meta"))
            advance_engine_bars(e, sid, "sig", asof, tdates, panels, bench_close, cfg, perf_store)
            if getattr(e, "_day_closed", None) == asof:
                # 残差2（a1de mail#2002）：当日已收盘确认的旧仓 mark 校到官方 close
                # （已在同靶心跳跳过 submit 的路径也覆盖）
                prime_confirmed_close_marks(e, asof, cfg)

        # 新加入信号未提交目标前不算首日；给「已有目标但还没结算过」的信号补提交
        # 在 Fixed Share 计算前提交所有信号目标（W_target 来自今日信号目标持仓）
        for sid in signals_map:
            ent = registry[sid]
            if ent.get("target_asof") != asof:
                continue
            tp = ent.get("target_portfolio") or {}
            # 新信号首次必提交；代码变更/手动重决策时即使空仓目标也要提交以清掉旧仓
            e = get_engine(sid, "sig", cfg, meta=ent.get("meta"))
            prog_now = get_prog(e)
            if prog_now.get("last_decided_asof") == asof and not allow_redecide:
                continue
            allow_r = bool(allow_redecide) and ent.get("target_asof") == asof
            ok_sub, info = submit_signal_targets(e, sid, asof, tp, allow_redecide=allow_r)
            ent["last_submit_ok"] = ok_sub
            ent["last_submit_info"] = str(info)[:160]

        # 5) Fixed Share 资金权重更新（只对已跨过至少一个完整交易日的信号给表现奖励）
        write_status(running=True, phase="fixed_share")
        # 幂等（司衡 2026-12-31 自查）：Fixed Share 每个 asof 只能 step 一次。同一 asof
        # 被重结算（信号代码变更 / 手工 force / 数据修复吸收）时，w_prev 若读 weights.json
        # 顶层 weights 就是「已经为本 asof step 过」的结果 → 会被再 step 一次，12-31 因此
        # 被连 step 了 5 次（权重偏离规范单步至 2 位小数）。这里改为取 history 中
        # 「最近一个早于 asof 的日期」的权重作为 w_prev（该日收盘后的权重 = 次日 step 的起点）；
        # history 还没有更早行（首日）才退回顶层 weights。
        w_prev = select_weights_prev(C.read_json(WEIGHTS_P, {}) or {}, asof)
        ex_rets = {}
        for sid in active_keys:
            rows = perf_store["perf"].get(sid, [])
            # 仅使用已经有过真实建仓结算（非 init_day 且 pos_w > 0 或已有过非 init 记录）的样本
            real = [r["ex_ret"] for r in rows if not r.get("init_day") and r.get("date") <= asof]
            # 若信号刚建仓第一天 close→open 已成交但尚未经历完整收盘，也允许纳入（有持仓即算）
            ex_rets[sid] = real[-60:]
        fs_cfg = cfg["fixed_share"]
        w_new, w_detail = A.compute_capital_weights(w_prev, ex_rets, active_keys, fs_cfg=fs_cfg)
        # leak / 异常信号在前端展示全量 w（leak 展示其火种权重但不进母组合）
        all_w_display = dict(w_new)
        leak_keys = [sid for sid in signals_map if sid not in w_new and registry[sid].get("leak_suspect")]
        if leak_keys and w_new:
            # 给看板一个参考火种展示值（不占用母组合资金）
            nlk = len(leak_keys)
            for k in leak_keys:
                all_w_display[k] = min(float(fs_cfg.get("max_single", 0.15)), float(fs_cfg.get("alpha", 0.15)) / nlk)

        tp_map = {k: registry[k]["target_portfolio"] for k in active_keys}
        w_mother = A.synthesize_mother_target(w_new, tp_map)
        # 母引擎单票硬上限削顶保护（只削顶不补敞口，避免超上限被引擎整单拒收）
        em_tmp = get_engine("mother", "mother", cfg)
        mcap = float(em_tmp.cfg.get("max_single_weight", 0.1))
        w_mother = {s: min(round(w, 8), mcap) for s, w in w_mother.items() if min(w, mcap) > 1e-6}

        # 6) 母组合引擎：推进至 asof 收盘并提交母组合目标
        write_status(running=True, phase="mother_ledger")
        em = get_engine("mother", "mother", cfg)
        advance_engine_bars(em, "mother", "mother", asof, tdates, panels, bench_close, cfg, perf_store)
        if getattr(em, "_day_closed", None) == asof:
            prime_confirmed_close_marks(em, asof, cfg)
        # 确保母组合目标对应的行情 bar 已 prime（已在 advance_engine_bars 喂过 asof close，直接提交）
        targets_m = [{"symbol": s, "weight": w, "declare": True} for s, w in sorted(w_mother.items()) if w > 0]
        allow_zero = bool(cfg.get("mother", {}).get("allow_zero_target", True))
        # 仅当全体信号都异常（active_keys 为空）时保守维持旧仓；信号正常看空空仓则尊重并提交清仓目标
        if targets_m or (allow_zero and active_keys):
            m_sub = submit_signal_targets(em, "mother", asof, w_mother, allow_redecide=allow_redecide)
        else:
            m_sub = (False, "empty_active_pool_keep_previous_target")

        # 持久化账本统计
        C.atomic_write_json(PERF_P, perf_store["perf"])
        C.atomic_write_json(MCURVE_P, perf_store["mother_rows"])
        wdoc = C.read_json(WEIGHTS_P, {}) or {}
        hist = wdoc.get("history") or []
        hist = [h for h in hist if h.get("date") != asof]
        hist.append({"date": asof, "weights": {k: round(v, 6) for k, v in w_new.items()}})
        hist = hist[-400:]
        C.atomic_write_json(WEIGHTS_P, {"asof": asof, "weights": w_new, "display_weights": all_w_display,
                                        "detail": w_detail, "mother_target": w_mother,
                                        "mother_submit": m_sub[1], "history": hist})

        # 7) 报告与看板
        write_status(running=True, phase="report")
        board = build_board(asof, cfg, registry, perf_store, w_new, all_w_display, w_detail,
                            w_mother, tdates, bench_close, res_by_sid, reason, m_sub)
        C.atomic_write_json(os.path.join(C.BASE, "web", "board.json"), board)
        md = render_markdown(board)
        os.makedirs(os.path.join(C.BASE, "reports"), exist_ok=True)
        with open(os.path.join(C.BASE, "reports", f"{asof}.md"), "w", encoding="utf-8") as f:
            f.write(md)
        with open(os.path.join(C.BASE, "reports", "latest.md"), "w", encoding="utf-8") as f:
            f.write(md)
        C.atomic_write_json(os.path.join(C.BASE, "reports", "latest.json"), board)

        pushed = {"sent": 0, "failed": 0, "results": {}}
        if notify and cfg["schedule"].get("peer_report", True):
            pushed = deliver_report_once(board, md, cfg, fp)

        leak_now = sum(1 for ent in registry.values() if ent.get("present", True) and ent.get("leak_suspect"))
        write_status(running=False, phase="idle", last_settled_asof=asof, last_fingerprint=fp,
                     last_settle_ts=time.time(), last_settle_duration_s=round(time.time() - t_start, 2),
                     last_reason=reason, n_active=len(active_keys), n_signals=len(signals_map),
                     n_leak=leak_now, retired_orders_canceled=retired_canceled)
        return {"ok": True, "asof": asof, "n_signals": len(signals_map), "n_active": len(active_keys),
                "mother_nav": board["mother"]["nav"], "mother_excess_nav": board["mother"]["excess_nav"],
                "mother_target_n": len(w_mother), "mother_submit": m_sub[1],
                "pushed": pushed, "duration_s": round(time.time() - t_start, 2)}
    except Exception as e:
        import traceback
        tb = traceback.format_exc()[-1500:]
        write_status(running=False, phase="error", error=f"{type(e).__name__}: {e}", traceback=tb)
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "traceback": tb}
    finally:
        try:
            EXEC_LOCK.release()
        except Exception:
            pass
        try:
            fcntl.flock(lockf.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        lockf.close()


def build_board(asof, cfg, registry, perf_store, w_new, all_w_display, w_detail, w_mother,
                tdates, bench_close, res_by_sid, reason, m_sub):
    cash_init = float(cfg["mother"]["cash_initial"])
    mrows = perf_store.get("mother_rows", [])
    # 基准净值序列：以母组合首记录日的前一交易日为 1.0 基准
    mcurve = []
    b_nav = 1.0
    prev_b = None
    peak_eq = None
    for r in mrows:
        d = r["date"]
        bc = bench_close.get(d)
        if prev_b is not None and bc and prev_b > 0:
            b_nav *= bc / prev_b
        if bc:
            prev_b = bc
        elif prev_b is not None:
            pass
        nav = r["equity"] / cash_init
        # 若首行之前 benchmark 有涨跌而母组合是现金建仓日，用首行 bench_ret 校准 b_nav
        if not mcurve:
            br0 = r.get("bench_ret") or 0.0
            b_nav = 1.0 * (1.0 + br0)
            prev_b = bc or prev_b
        peak_eq = nav if peak_eq is None else max(peak_eq, nav)
        dd = (nav / peak_eq - 1.0) if peak_eq > 0 else 0.0
        mcurve.append({"date": d, "equity": r["equity"], "nav": round(nav, 6), "bench_nav": round(b_nav, 6),
                       "excess_nav": round(nav / b_nav, 6) if b_nav > 0 else None,
                       "dd": round(dd, 6), "pos_w": r.get("pos_w"), "fills": r.get("fills")})

    m_last = mcurve[-1] if mcurve else {"nav": 1.0, "bench_nav": 1.0, "excess_nav": 1.0, "dd": 0.0, "date": asof}
    # 用真实账本权益覆盖最新一行净值（若收盘后账本与 curve 一致，两者相等）
    em = _ENG_CACHE.get("mother:mother")
    m_positions = []
    m_cash = None
    m_eq = None
    m_pending_n = 0
    if em is not None:
        m_eq = round(float(em.equity()), 2)
        m_cash = round(float(em.cash), 2)
        m_pending_n = sum(1 for o in em.orders.values() if o.get("state") in ("open", "pending"))
        m_positions = sorted(
            [{"symbol": s, "qty": p["qty"], "price": em.last_price(s),
              "weight": round(em.position_weight(s), 5)} for s, p in em.pos.items() if p.get("qty")],
            key=lambda x: -x["weight"])
    # a1de mail#2002 残差1：同一面板不能有两个权益基数。已结算到当前 asof 时，
    # equity/nav/excess/dd/ret_pct 统一取 mother_curve 末行（不可变权威），实时引擎
    # 估值（现金+Σqty×marks）只作为 equity_live 另列；两者不一致时明示差额。
    curve_eq = m_last.get("equity")
    curve_asof_ok = bool(m_last.get("date") == asof and curve_eq is not None)
    equity_live = m_eq
    equity = float(curve_eq) if curve_asof_ok else (m_eq if m_eq is not None else m_last.get("equity", cash_init))
    equity_basis = ("mother_curve" if curve_asof_ok
                    else ("engine_live" if m_eq is not None else "curve_fallback"))
    equity_live_diff = (round(float(m_eq) - float(curve_eq), 2)
                        if (curve_asof_ok and m_eq is not None) else None)
    nav_live = (round(float(equity_live) / cash_init, 6) if equity_live is not None else None)

    sig_cards = []
    for sid, ent in sorted(registry.items()):
        if not ent.get("present", True) and sid not in perf_store["perf"]:
            continue
        rows = perf_store["perf"].get(sid, [])
        ex_series = [r["ex_ret"] for r in rows if not r.get("init_day")]
        rets = [r["ret"] for r in rows if not r.get("init_day")]
        n_fwd = len(ex_series)
        mean_ex = (sum(ex_series) / n_fwd) if n_fwd else None
        # 累计净值（非 init 行复利）
        sig_nav = 1.0
        for r in rows:
            if not r.get("init_day"):
                sig_nav *= (1.0 + (r.get("ret") or 0.0))
        tp = ent.get("target_portfolio") or {}
        top_hold = sorted(tp.items(), key=lambda kv: -kv[1])[:6]
        sig_cards.append({
            "sid": sid, "author": ent.get("author"), "name": (ent.get("meta") or {}).get("name") or sid,
            "thesis": (ent.get("meta") or {}).get("thesis") or "",
            "present": ent.get("present", True),
            "status": ent.get("last_status") or "pending", "error": ent.get("last_error"),
            "n_scores": ent.get("n_scores"),
            "empty_signal_day": bool(ent.get("empty_signal_day")),
            "constant_signal_day": bool(ent.get("constant_signal_day")),
            "elapsed": ent.get("last_elapsed"), "leak_suspect": bool(ent.get("leak_suspect")),
            "leak_detail": ent.get("leak_detail"), "top_n": ent.get("top_n"),
            "horizon_days": ent.get("horizon_days"),
            "w_capital": round(w_new.get(sid, 0.0), 6),
            "w_display": round(all_w_display.get(sid, 0.0), 6),
            "r_z": (w_detail.get(sid) or {}).get("r_z"),
            "n_fwd_days": n_fwd, "mean_ex_bps": (round(mean_ex * 10000, 2) if mean_ex is not None else None),
            "cum_ret_pct": round((sig_nav - 1.0) * 100, 3),
            "pos_w_latest": (rows[-1].get("pos_w") if rows else None),
            "target_asof": ent.get("target_asof"), "n_targets": len(tp),
            "top_holdings": [{"symbol": s, "w": w} for s, w in top_hold],
            "last_submit_ok": ent.get("last_submit_ok"),
        })
    sig_cards.sort(key=lambda x: (-x["w_capital"], -x["w_display"], x["sid"]))

    # 因子库时代权重对比不必保留；只列母组合最新目标持仓 top30
    mt_sorted = sorted(w_mother.items(), key=lambda kv: -kv[1])[:30]
    now_s = C.now_bj().strftime("%Y-%m-%d %H:%M:%S")
    return {
        "asof": asof, "generated_at": now_s, "reason": reason,
        "mother": {
            "cash_initial": cash_init,
            "equity": round(equity, 2), "equity_basis": equity_basis,
            "equity_live": equity_live, "equity_live_diff": equity_live_diff,
            "nav_live": nav_live,
            "cash": m_cash,
            "nav": m_last["nav"], "bench_nav": m_last["bench_nav"], "excess_nav": m_last["excess_nav"],
            "dd": m_last["dd"],
            "ret_pct": round((m_last["nav"] - 1.0) * 100, 4),
            "bench_ret_pct": round((m_last["bench_nav"] - 1.0) * 100, 4),
            "excess_ret_pct": round(((m_last.get("excess_nav") or 1.0) - 1.0) * 100, 4),
            "pos_w": m_last.get("pos_w"), "fills_total_rows": sum(r.get("fills", 0) or 0 for r in mrows),
            "n_positions": len(m_positions), "pending_orders": m_pending_n,
            "submit_info": m_sub[1], "target_n": len(w_mother),
            "top_targets": [{"symbol": s, "w": w} for s, w in mt_sorted],
            "top_positions": m_positions[:20],
        },
        "mother_curve": mcurve[-260:],
        "n_signals": sum(1 for s in registry.values() if s.get("present", True)),
        "n_active_capital": len(w_new),
        "signals": sig_cards,
        "fixed_share_cfg": cfg.get("fixed_share"),
        "signal_cfg": cfg.get("signal"),
    }


def render_markdown(board):
    m = board["mother"]
    lines = [
        f"# 百川信号池每日归因简报（asof {board['asof']}）",
        "",
        f"生成时间：{board['generated_at']}（北京时间） | 触发：{board['reason']}",
        "",
        f"## 母组合（真撮合 · 初始 {m['cash_initial']/1e4:.0f} 万）",
        f"- 净值 **{m['nav']:.4f}**（{m['ret_pct']:+.2f}%） vs 沪深300 **{m['bench_nav']:.4f}**（{m['bench_ret_pct']:+.2f}%） | 相对净值 **{m['excess_nav']:.4f}**（{m['excess_ret_pct']:+.2f}%） | 最大回撤 {m['dd']*100:.2f}%",
        f"- 权益 {m['equity']}（口径 {m.get('equity_basis')}"
        + (f"；实时估值 {m.get('equity_live')}，差 {m.get('equity_live_diff')}"
           if m.get('equity_live_diff') not in (None, 0) else "")
        + f"），现金 {m['cash']}，股票仓位 {((m.get('pos_w') or 0)*100):.1f}%，持仓只数 {m['n_positions']}，挂单 {m['pending_orders']}",
        f"- 母目标已提交（{m['target_n']} 只）：`{m['submit_info']}`",
        "",
        "## 信号资金权重与前向表现（Fixed Share 连续分配，无 20 日硬门）",
        "| 信号 | 资金权重 | 日超额(均值bp) | 前向天数 | 累计收益 | r_z | 状态 | 目标数 | 前5持仓 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for s in board["signals"][:40]:
        st = s["status"] + ("·空仓日" if s.get("empty_signal_day") else "") \
            + ("·全常数" if s.get("constant_signal_day") else "") \
            + ("·LEAK剔除" if s["leak_suspect"] else "") \
            + ("·0分" if (s.get("status") == "ok" and not s.get("n_scores")
                          and not s.get("empty_signal_day")) else "")
        hold = ", ".join(h["symbol"] for h in s["top_holdings"][:5])
        bps = f"{s['mean_ex_bps']:.1f}" if s["mean_ex_bps"] is not None else "-"
        rz = f"{s['r_z']:.2f}" if s["r_z"] is not None else "-"
        lines.append(f"| `{s['sid']}` | {s['w_capital']*100:.2f}% | {bps} | {s['n_fwd_days']} | {s['cum_ret_pct']:+.2f}% | {rz} | {st} | {s['n_targets']} | {hold} |")
    lines += [
        "",
        "## 自助入口（研究员直接可用，无需任何审批）",
        "- 投稿/改策略：在 `/data/share/stock-live/signals/<你的id>__<名字>/signal.py` 写 `factor(ctx)`，可选 `meta.json`（`top_n`/`horizon_days`/`author`/`thesis`/`params`）。下一轮自动上架。",
        "- 立即触发评估：`curl -X POST http://127.0.0.1:9535/run_now -H 'Content-Type: application/json' -d '{}'`（代码已变会自动重算目标并重决策；撤单保护防重复买）。",
        "- 改资金分配/敞口参数：直接编辑 `/data/share/stock-live/config.json`（`fixed_share`、`signal.target_exposure` 等，热读取，无需重启）。",
        "- 平台代码/引擎升级后自重启：`curl -X POST http://127.0.0.1:9535/restart`（systemd 5 秒内自动拉起新代码，账本不丢）。",
        f"- 完整说明见 `/data/share/stock-live/README.md`，示例 ctx 已落盘 `state/ctx/ctx_{board['asof']}.json`。",
        "",
    ]
    return "\n".join(lines)


def peer_recipients():
    raw = C.read_json(os.path.join(C.BASE, "agents.json"), {}) or {}
    return {aid: info for aid, info in raw.items()
            if (info.get("inbox_address") or info.get("address"))
            and (info.get("inbox_token") or info.get("token"))}


def deliver_report_once(board, md, cfg, fp):
    """Deliver each report key once per recipient; retry only failed/new inboxes."""
    anchor_base()
    path = os.path.join(STATE_DIR, "last_peer_report.json")
    last_pr = C.read_json(path, {}) or {}
    asof = board["asof"]
    report_key = C.now_bj().strftime("%Y-%m-%d") + ":" + asof + ":" + fp
    recipients = peer_recipients()
    delivered = dict(last_pr.get("delivered") or {})
    pending = {aid: info for aid, info in recipients.items() if delivered.get(aid) != report_key}
    if not pending:
        return {"sent": 0, "failed": 0, "results": {}, "skipped": "all_recipients_delivered"}
    pushed = push_reports_to_agents(board, md, cfg, agents_override=pending)
    for aid, result in (pushed.get("results") or {}).items():
        if result == "ok":
            delivered[aid] = report_key
    C.atomic_write_json(path, {"asof": asof, "fp": fp, "report_key": report_key,
                               "at": C.now_bj().isoformat(), "pushed": pushed,
                               "delivered": delivered})
    return pushed


def push_reports_to_agents(board, md, cfg, agents_override=None):
    agents = peer_recipients() if agents_override is None else agents_override
    out = {"sent": 0, "failed": 0, "results": {}}
    if not agents:
        return out
    m = board["mother"]
    top_lines = []
    for s in board["signals"][:12]:
        tag = s["status"] + ("·空仓日" if s.get("empty_signal_day") else "") \
            + ("·全常数" if s.get("constant_signal_day") else "")
        top_lines.append(f"  - {s['sid']}: 权重{s['w_capital']*100:.2f}% 前向{s['n_fwd_days']}日均超额{s['mean_ex_bps']}bp 状态{tag}")
    text = (
        f"【百川信号池 {board['asof']} 收盘归因（平台自动直投）】\n"
        f"母组合净值 {m['nav']:.4f}（{m['ret_pct']:+.2f}%），沪深300 {m['bench_nav']:.4f}（{m['bench_ret_pct']:+.2f}%），"
        f"相对净值 {m['excess_nav']:.4f}，实际股票仓位 {((m.get('pos_w') or 0)*100):.1f}%，持仓 {m['n_positions']} 只。\n"
        f"活跃资金分配信号 {board['n_active_capital']}/{board['n_signals']}：\n"
        + "\n".join(top_lines)
        + "\n\n请读取完整简报 /data/share/stock-live/reports/latest.md（或最新 <asof>.md），"
          "根据归因自主改进你的信号或提交新信号到 signals/<sid>/signal.py。无审批、无闸；"
          "改完可立即 curl -X POST http://127.0.0.1:9535/run_now 触发重算。"
    )
    mx = int(cfg["schedule"].get("peer_report_max_chars", 6500))
    if len(text) > mx:
        text = text[:mx - 50] + "\n…（截断，完整见 reports/latest.md）"
    for aid, info in agents.items():
        addr = (info.get("inbox_address") or info.get("address") or "").rstrip("/")
        tok = info.get("inbox_token") or info.get("token") or ""
        if not addr or not tok:
            out["failed"] += 1
            out["results"][aid] = "no_address_or_token"
            continue
        url = addr + "/inbox?token=" + urllib.parse.quote(str(tok), safe="")
        body = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json", "X-Peer-Id": "pool"})
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                ok = resp.status == 200
        except Exception as e:
            ok = False
            out["results"][aid] = f"{type(e).__name__}: {e}"[:120]
        if ok:
            out["sent"] += 1
            out["results"][aid] = "ok"
        else:
            out["failed"] += 1
            out["results"].setdefault(aid, "HTTP non-200")
    return out


def _heal_missing_open_orders_locked(cfg=None):
    """兜底自愈：母组合与已决策信号的挂单若在重启/中断中丢失且未成交，补挂 target。

    安全条件：open/pending 挂单数为 0（不存在旧挂单，_diff_orders 只按真实持仓差分下单，绝不重买）。

    a1de mail#3610 补充1：直接用 REGISTRY_P/WEIGHTS_P，函数体首行也 anchor_base()。
    """
    anchor_base()
    cfg = cfg or C.load_config()
    registry = C.read_json(REGISTRY_P, {}) or {}
    healed = {}
    # 提示4（a1de mail#2002）：已退市账本残留 open 单永不被喂价/TTL，静默清退留痕
    try:
        retired = cancel_retired_signal_orders(registry, cfg)
        if retired:
            healed["_retired_orders_canceled"] = retired
    except Exception as exc:  # noqa: BLE001
        healed["_retired_orders_canceled"] = f"error: {type(exc).__name__}: {exc}"[:120]
    # mother
    try:
        em = get_engine("mother", "mother", cfg)
        prog = get_prog(em)
        wdoc = C.read_json(WEIGHTS_P, {}) or {}
        wmother = wdoc.get("mother_target") or {}
        if (prog.get("last_decided_asof") and prog.get("last_bar_date") == prog.get("last_decided_asof")
                and wmother):
            open_n = sum(1 for o in em.orders.values() if o.get("state") in ("open", "pending"))
            if open_n == 0:
                ok, info = submit_signal_targets(em, "mother", prog["last_decided_asof"], wmother, allow_redecide=False)
                healed["mother"] = [ok, str(info)[:80]]
    except Exception as e:
        healed["mother"] = [False, str(e)[:100]]
    for sid, ent in (registry or {}).items():
        if not ent.get("present", True):
            continue
        tp = ent.get("target_portfolio") or {}
        if not tp or not ent.get("target_asof"):
            continue
        try:
            e = get_engine(sid, "sig", cfg)
            prog = get_prog(e)
            if prog.get("last_decided_asof") != ent["target_asof"] or prog.get("last_bar_date") != ent["target_asof"]:
                continue
            open_n = sum(1 for o in e.orders.values() if o.get("state") in ("open", "pending"))
            if open_n == 0:
                ok, info = submit_signal_targets(e, sid, ent["target_asof"], tp, allow_redecide=False)
                healed[sid] = [ok, str(info)[:80]]
        except Exception as ex:
            healed[sid] = [False, str(ex)[:100]]
    return healed


def heal_missing_open_orders(cfg=None):
    """Serialized heartbeat: never overlap another heal or a formal settlement."""
    anchor_base()
    if not _HEAL_THREAD_LOCK.acquire(blocking=False):
        return {"skipped": "another_heal_running"}
    lockf = None
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        lockf = open(LOCK_P, "w")
        try:
            fcntl.flock(lockf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"skipped": "settlement_busy"}
        return _heal_missing_open_orders_locked(cfg)
    finally:
        if lockf is not None:
            try:
                fcntl.flock(lockf.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            lockf.close()
        _HEAL_THREAD_LOCK.release()


# ============================================================================
# 盘中实时执行（docs/EXECUTION_INTRADAY_PLAN.md；司衡 a94c 2026-12-30）
# ============================================================================

def _intraday_cfg(cfg):
    ex = (cfg or {}).get("execution") or {}
    return {
        "mode": str(ex.get("mode") or "daily_replay").lower(),
        "bar_minutes": int(ex.get("bar_minutes") or 5),
        "poll_seconds": int(ex.get("poll_seconds") or 20),
        "fetch_workers": int(ex.get("fetch_workers") or 4),
        "fetch_timeout_s": float(ex.get("fetch_timeout_s") or 10.0),
        "fetch_retries": int(ex.get("fetch_retries") or 2),
        "source": str(ex.get("source") or "sina"),
        "close_confirm_hms": str(ex.get("close_confirm_hms") or "15:05:00"),
        "mkt_minute_fallback": bool(ex.get("mkt_minute_fallback", True)),
    }


def write_intraday_status(**kw):
    anchor_base()
    cur = C.read_json(INTRADAY_STATUS_P, {}) or {}
    cur.update(kw)
    cur["updated_at"] = C.now_bj().strftime("%Y-%m-%d %H:%M:%S")
    C.atomic_write_json(INTRADAY_STATUS_P, cur)
    return cur


def _intraday_engine_targets(cfg):
    """哪些账本需要盘中喂：母组合 + 所有已决策且有目标的活跃信号子账户。

    返回 {key: (kind, sid_or_mother)}。

    a1de mail#3610 补充1：直接用 REGISTRY_P，函数体首行也 anchor_base()。
    """
    anchor_base()
    out = {"mother": ("mother", "mother")}
    registry = C.read_json(REGISTRY_P, {}) or {}
    for sid, ent in sorted(registry.items()):
        if not ent.get("present", True):
            continue
        if not (ent.get("target_portfolio") or {}):
            continue
        out[sid] = ("sig", sid)
    return out


def _bar_slot_hms(cur_hms, minutes):
    """给定当前 HH:MM:SS，返回当前已完成的分钟 bar 槽位（HH:MM:00）；09:35 前返回 None。"""
    hh, mm, _ = [int(x) for x in (cur_hms.split(":") + ["0", "0"])[:3]]
    m = hh * 60 + mm
    if m < 9 * 60 + 35:
        return None
    m = min(m, 15 * 60)
    if m > 11 * 60 + 30 and m < 13 * 60 + 5:
        m = 11 * 60 + 30
    k = (m - (9 * 60 + 30)) // max(1, int(minutes))
    bm = 9 * 60 + 30 + k * max(1, int(minutes))
    return f"{bm // 60:02d}:{bm % 60:02d}:00"


def _intraday_ledger_symbols(e, prog, date=None):
    """该账本当日需要喂的标的：现行目标 ∪ 持仓 ∪ 未结挂单（+ 当日 prog 兜底）。"""
    syms = set()
    cur = getattr(e, "current_target", None) or {}
    for t in cur.get("targets") or []:
        syms.add(str(t.get("symbol")).lower())
    for s in (e.pos or {}):
        syms.add(str(s).lower())
    for o in (e.orders or {}).values():
        if o.get("state") in ("open", "pending"):
            syms.add(str(o.get("symbol")).lower())
    # 若盘中重启后目标未重放（不应发生），用 prog 里记录的相关标的兜底。
    # a1de mail#2718 G：只认「当日」的 intraday_syms（prog.intraday_date == date）——
    # 否则新交易日首 tick 会把上一日独有标的带进 need_syms：① 每 tick 多抓陈旧标的分钟；
    # ② deferred 判据是账本 syms 全集 → 陈旧标的任一未确认就整日推迟 15:00 批 →
    # settle 无正当理由走 intraday_partial_close（exec_path 错标）。
    if date is None:
        # 兼容旧的两参调用：只在「现行目标为空（目标未重放）」时才兜底
        use_fb = not (cur.get("targets"))
    else:
        use_fb = (prog.get("intraday_date") == date)
    if use_fb:
        fb = [str(s).lower() for s in (prog.get("intraday_syms") or [])]
        if cur.get("targets"):
            # a1de mail#2780 G2：目标已经重放时，prog 只是当日执行进度的历史快照，
            # 不能把同日已退出且已无持仓/挂单的古早标的再并回来。prog 只允许补
            # 「现行目标 ∪ 持仓 ∪ 未结挂单」集合内的标的（实际上就是幂等交集）。
            # 真正需要完整兜底的是 current_target.targets 为空（重启后目标尚未重放）
            # 的恢复路径；此时保留原有保险，避免漏喂旧仓/挂单。
            fb = [s for s in fb if s in syms]
        for s in fb:
            syms.add(s)
    return sorted(syms)


def _prime_prev_day_for_intraday(e, date, syms, cfg):
    """喂 D 日第一根分钟 bar 之前，用 D-1 日线 raw bar prime Engine 的 prev_close。

    Engine._replay 重启后清空 bars/prev_close；不 prime 则 _limit_prices 拿不到昨收、
    涨跌停失效、_on_new_trading_day 也拿不到 prev_close。只写内存，不落账本事件。
    """
    if not syms:
        return 0
    prev_days = [d for d in _recent_trade_dates(date, 8) if d < date]
    if not prev_days:
        return 0
    pd = prev_days[-1]
    raw_map = M.ensure_bars(sorted(syms), (datetime.strptime(pd, "%Y-%m-%d")
                                           - timedelta(days=20)).strftime("%Y-%m-%d"),
                            pd, cfg=cfg, allow_net=False)
    pts = C.get_parse_cn_ts()
    n = 0
    for s in syms:
        b = (raw_map.get(s) or {}).get(pd)
        if not b or not b.get("close"):
            continue
        bb = dict(b, symbol=s, ts=pd)
        e.bars[s] = bb
        # 与 Engine._on_new_trading_day 同口径：昨收 = 昨日 raw 收盘（除权参考价由 action bar 自己算）
        e.prev_close[s] = float(b["close"])
        n += 1
    if n:
        e.bar_now = pts(f"{pd}T15:00:00") or e.bar_now
        if getattr(e, "trading_day", None) is None:
            e.trading_day = pd
    return n


def _recent_trade_dates(date, n=8):
    """cache/bars 指数（sh000300）中 ≤ date 的最近 n 个交易日。只读本地缓存。"""
    loc = M.load_local_bars("sh000300")
    ds = sorted(k for k in loc if k <= date)
    return ds[-n:]


_DAY_ACT_CACHE = {}


def _day_actions_for(syms, date, cfg):
    """取当日公司行动（含 D 日除权的标的），供挂到第一根分钟 bar。

    窗口从 history_start 起（历史表已修成不再按调用窗口截断，见 market.get_actions_map
    2027-01-01；这里的宽窗口只是保证当日事件不漏）。allow_net=True 走每日一次增量刷新（今日已刷过则不再拉网）。
    进程内按 (date) 记忆：39 个账本共享同一份当日事件（只在首 tick 算一次）。
    """
    ck = date
    if ck in _DAY_ACT_CACHE:
        return _DAY_ACT_CACHE[ck]
    # a1de mail#3226（2099 散表污染）：合成未来日（单测/探针用 2099-01-05）不得触发公司行动
    # 抓取与落盘——get_actions_map 会以 end=2099 写 cache/actions/*-2099-*.json 并重写
    # cache/actions_consol（含未来除权键）。未来日没有「当日公司行动」可言，直接空表；
    # 真实交易日（含盘中当日）行为不变。
    if date > C.today_bj():
        _DAY_ACT_CACHE[ck] = {}
        return {}
    hstart = cfg["data"]["history_start"]
    raw_map = M.ensure_bars(sorted(syms), (datetime.strptime(date, "%Y-%m-%d")
                                           - timedelta(days=20)).strftime("%Y-%m-%d"),
                            date, cfg=cfg, allow_net=False)
    acts = {}
    for allow in (True, False):
        try:
            acts = M.get_actions_map(sorted(syms), hstart, date, raw_map, cfg=cfg,
                                     allow_net=allow, refresh_daily=allow) or {}
            break
        except Exception:
            acts = {}
    out = {str(s).lower(): a.get(date) for s, a in acts.items()
           if isinstance(a, dict) and isinstance(a.get(date), dict)}
    _DAY_ACT_CACHE[ck] = out
    return out


def _latest_minute_px(mmap, date, cur_hms):
    """{symbol: 最新已完成分钟 bar close}（只取 date 当日、ts <= cur_hms）。"""
    out = {}
    for s, bars in (mmap or {}).items():
        last = None
        for mb in bars or []:
            ts = str(mb.get("ts") or "")
            if not ts.startswith(date) or ts[11:19] > cur_hms:
                continue
            if last is None or ts >= last[0]:
                last = (ts, mb)
        if last and last[1].get("close"):
            out[s] = float(last[1]["close"])
    return out


def _minutes_to_engine_bars(sym, mbar, date, first_of_day, action=None, prev_close=None):
    """分钟 bar（新浪/东财）→ Engine feed_bars 格式。"""
    ts = mbar.get("ts") or (date + "T" + str(mbar.get("day", ""))[11:19])
    b = {"symbol": sym, "ts": ts,
         "open": float(mbar["open"]), "high": float(mbar["high"]),
         "low": float(mbar["low"]), "close": float(mbar["close"]),
         "volume": float(mbar.get("volume") or 0.0)}
    if prev_close is not None:
        b["prev_close"] = float(prev_close)
    if first_of_day and action:
        b["action"] = {k: action.get(k) for k in
                       ("date", "share_mult", "cash_div", "source", "validated", "ref_ratio")}
    return b


def intraday_run_once(date=None, now=None, allow_net=True, cfg=None,
                      force_catchup=False, engines_filter=None, symbols_override=None,
                      minutes_override=None, write_status=True):
    """盘中执行一次 tick：抓当日已完成分钟 bar → 逐账本按 (账本, ts) 增量喂给官方 Engine 撮合。

    幂等：每账本 engine state 的 stock_live 进度记 intraday_date/intraday_last_ts/
    intraday_fills/intraday_done_date/intraday_syms，同一 ts 绝不重复喂；
    盘中重启从 intraday_last_ts 之后 catch-up 补喂（payload ts 仍是真实分钟时刻）。
    返回摘要 dict（供测试与 /status 使用）。
    """
    cfg = cfg or C.load_config()
    anchor_base()
    ex = _intraday_cfg(cfg)
    now = now or C.now_bj()
    date = date or now.strftime("%Y-%m-%d")
    # 当前已完成分钟槽位（同一槽位内只拉一次网，其余 tick 用缓存）
    cur_hms0 = now.strftime("%H:%M:%S")
    if date < now.strftime("%Y-%m-%d"):
        cur_hms0 = "15:00:00"
    slot_hms = _bar_slot_hms(cur_hms0, ex["bar_minutes"])
    need_min_ts = (f"{date}T{slot_hms}") if slot_hms else None
    if minutes_override is None and not slot_hms:
        return {"date": date, "skipped": "before_first_bar", "engines": {},
                "bars_fed": 0, "fills": 0, "errors": [],
                "fetch": {"fetched": 0, "failed": 0, "sources": {}, "errors": {}},
                "skipped_done": [], "total_fills_today": None}
    with EXEC_LOCK:
        # 1) 收集所有需要喂的账本及其相关标的
        targets_map = _intraday_engine_targets(cfg)
        if engines_filter is not None:
            targets_map = {k: v for k, v in targets_map.items() if k in engines_filter}
        registry_snap = C.read_json(REGISTRY_P, {}) or {}
        engs = {}
        need_syms = set()
        for key, (kind, sid) in targets_map.items():
            meta = (registry_snap.get(sid) or {}).get("meta") if kind == "sig" else None
            try:
                e = get_engine(sid, kind, cfg, meta=meta)
            except Exception as exc:  # noqa: BLE001
                continue
            prog = get_prog(e)
            if prog.get("intraday_done_date") == date and not force_catchup:
                engs[key] = (e, prog, [])
                continue
            syms = _intraday_ledger_symbols(e, prog, date=date)
            if symbols_override is not None:
                syms = [s for s in syms if s in set(symbols_override)]
            engs[key] = (e, prog, syms)
            need_syms.update(syms)

        # 2) 取分钟行情：优先传参（测试）；否则按 cache/net
        mmap = {}
        fmeta = {"fetched": 0, "failed": 0, "sources": {}, "errors": {}, "mode": "param"}
        if minutes_override is not None:
            mmap = minutes_override
        elif need_syms:
            # 交易日闸：节假日（如元旦）指数没有当日分钟 bar → 直接跳过，避免每 20 秒白抓 189 只
            idx_bars, idx_src, idx_err = MIN.fetch_minutes(
                cfg["universe"].get("index_symbol", "sh000300"), date,
                scale=ex["bar_minutes"], timeout=ex["fetch_timeout_s"],
                retries=ex["fetch_retries"], source=ex["source"])
            if not idx_bars:
                # H8（a1de mail#2872）：waiting 本 tick 只做了指数闸探测，未跑个股抓取
                # 或任何账本引擎。fetch 必须描述这次真实探测，不能保留上一 tick 的
                # observed_at / failed / errors 冒充当前观测；指数暂无分钟由独立的
                # note/index_error 表达，不伪装成一次个股抓取失败（clean waiting=OK）。
                # H9（a1de）：指数闸失败有两类，不能都算「正常等待」——
                #   源明确答复「当日无分钟」（err 含 empty_<date>，休市/未开盘）→ index_status=empty；
                #   所有源都传输/解析失败（err 无 empty_<date>）→ index_status=error，
                #   此时 health 必须 WARN（否则网络整日断时 phase 全天 waiting、无任何告警）。
                # H9d（a1de）：聚合器可返回最多 300 字。分类必须看完整 idx_err，
                # 不能先按 160 字展示长度截断；否则首源长异常会遮住第二源的 empty 答复，
                # 把休市/未开盘误报成源故障。存储与 health 展示仍用有界文本。
                idx_err_full = (idx_err or "")
                idx_err_s = idx_err_full[:160]
                gate_empty = ("empty_" + date) in idx_err_full
                gate_fetch = {"fetched": 0, "failed": 0, "sources": {}, "errors": {},
                              "mode": "index_gate",
                              "index_symbol": cfg["universe"].get("index_symbol", "sh000300"),
                              "index_source": idx_src,
                              "index_status": ("empty" if gate_empty else "error"),
                              "index_error": idx_err_s,
                              "observed_at": now.isoformat(), "fetch_at": now.isoformat()}
                res = {"date": date, "skipped": "no_index_minutes",
                       "index_error": idx_err_s, "engines": {},
                       "bars_fed": 0, "fills": 0, "errors": [], "fetch": gate_fetch,
                       "skipped_done": [], "total_fills_today": None}
                if write_status:
                    # 与主路径一致，瞬态 errors 只描述本 tick；waiting 未跑引擎所以显式
                    # 清空。历史收盘确认仅以 prev_* 留档，不与当前指数闸观测混成一份。
                    prev = C.read_json(INTRADAY_STATUS_P, {}) or {}
                    fetch_now = dict(gate_fetch)
                    day_scoped = {}
                    if prev.get("date") != date:
                        # H9c：跨日 waiting 不沿用上一交易日的日域累计摘要（fills_today/
                        # last_bar_ts/bars_fed/engines/close_confirmed 都是当日口径）。
                        day_scoped = {"bars_fed": 0, "engines": 0, "fills_today": None,
                                      "last_bar_ts": None, "close_confirmed": None,
                                      "close_corrections": None, "close_unconfirmed": None,
                                      "close_unconfirmed_syms": None, "close_deferred": None,
                                      # H9e：未跑本日引擎，上一日单 tick 展示计数也清空。
                                      "fills_tick": None, "ref_refreshed": None}
                    if prev.get("date") == date:
                        prev_fetch = prev.get("fetch") or {}
                        for key in ("close_confirmation", "close_confirmation_summary"):
                            if key in prev_fetch:
                                fetch_now["prev_" + key] = prev_fetch[key]
                            elif "prev_" + key in prev_fetch:
                                fetch_now["prev_" + key] = prev_fetch["prev_" + key]
                    write_intraday_status(date=date, phase="waiting", error=None,
                                          note="index minutes not available yet",
                                          index_error=idx_err_s,
                                          empty_tick=True, fetch_skipped="no_index_minutes",
                                          errors=[], fetch=fetch_now, **day_scoped)
                return res
            mmap, fmeta = MIN.load_minutes(
                sorted(need_syms), date, scale=ex["bar_minutes"], allow_net=allow_net,
                force_refresh=True, workers=ex["fetch_workers"],
                timeout=ex["fetch_timeout_s"], retries=ex["fetch_retries"],
                source=ex["source"], need_min_ts=need_min_ts)

        # 15:00 集合竞价未收口时不日切；15:05+ 重抓新浪末根并用 mkt 官方 close 校正。
        close_confirmed = (date < now.strftime("%Y-%m-%d") or cur_hms0 >= ex["close_confirm_hms"])
        close_corrections = {}
        # a1de mail#2546 残留B：本 tick 是否已拿到「15:05 重抓成功」的 15:00 末根集合。
        # None = 未走确认（minutes_override 测试路径 / 未到 15:05）→ 保持旧行为；
        # set() = 已确认集合：15:00 末根只有在该集合内的标的才可喂引擎，
        # 任何未确认标的（重抓失败/缺 15:00）所在账本整日推迟 →
        # settle 的 advance_engine_bars 走 intraday_partial_close 用官方日线补喂（宁可晚、不可错）。
        close_confirmed_syms = None
        if close_confirmed and need_min_ts and need_min_ts[11:19] >= "15:00:00":
            close_syms = sorted(need_syms)
            # a1de mail#2634 D：need_syms 为空（全部账本 intraday_done_date==date → skipped_done，
            # 例如 15:05–15:30 之间服务重启丢了 intraday_loop 的 done_slot 再跑一 tick / 手工调用）
            # 时绝不进 15:05 段：refresh_close_minutes([]) 之后 summary(date, []) 会把
            # state/close_confirmation_<date>.json 重写成 n_confirmed=0/n_failed=0 的全 0 文件
            # （真失败也会被抹掉 → health 与 01-04 验收假绿）。空集就整个跳过、不写文件。
            if minutes_override is None and not close_syms:
                fmeta["close_confirmation_skipped"] = "no_symbols"
            if minutes_override is None and close_syms:
                # allow_sina_fill=False（a1de mail#2417）：15:05 时 mkt/d093 当日日线未入库
                # （16:25/16:32 才到），若允许新浪兜底会把「确认前」的 15:00 陈旧末根聚合成
                # 当日 cache/bars 行（自指来源）。这里只要官方行：没到就留空，refresh 用 15:05
                # 重抓的新浪真值，缺行由后续 settle/ctx 的 ensure_bars 按确认后分钟缓存补。
                daily_map = M.ensure_bars(close_syms, date, date, cfg=cfg, allow_net=True,
                                          allow_sina_fill=False)
                corrected, close_meta = MIN.refresh_close_minutes(
                    close_syms, date, scale=ex["bar_minutes"], timeout=ex["fetch_timeout_s"],
                    retries=ex["fetch_retries"], workers=ex["fetch_workers"], daily_map=daily_map)
                close_confirmed_syms = set(corrected)
                # 返回值含所有重抓末根；只有 close_correction 非空才允许同 ts 重喂。
                close_corrections = {s: b for s, b in corrected.items()
                                     if (close_meta.get("corrections") or {}).get(s)}
                fmeta["close_confirmation"] = close_meta
                # 15:05 验收机读冒烟（a1de mail#2417）：确认汇总落盘 state/close_confirmation_<date>.json
                # （n_confirmed/n_corrected/volume_aligned/official_sources；self_referential 必须 False）。
                try:
                    # a1de mail#2634 D：汇总口径一律是「当日分钟缓存全目录」（syms=None），
                    # 不是本 tick 的 close_syms——否则部分账本推迟/已 done 时只按子集重写，
                    # 文件里 n_confirmed/n_failed 会缩水（与 15:05 首次写入不一致）。
                    summ = MIN.close_confirmation_summary(date)
                    C.atomic_write_json(os.path.join(STATE_DIR, f"close_confirmation_{date}.json"),
                                        dict(summ, written_at=C.now_bj().isoformat()))
                    fmeta["close_confirmation_summary"] = {
                        k: summ.get(k) for k in ("n_confirmed", "n_corrected", "close_aligned",
                                                 "volume_aligned", "official_sources",
                                                 "self_referential")}
                except Exception as exc:  # noqa: BLE001
                    fmeta["close_confirmation_summary_error"] = f"{type(exc).__name__}: {exc}"[:160]
                for sym, last in corrected.items():
                    rows = [b for b in (mmap.get(sym) or []) if b.get("ts") != last.get("ts")]
                    rows.append(last)
                    mmap[sym] = sorted(rows, key=lambda b: str(b.get("ts")))
        union_syms = sorted(need_syms)
        # 3) 每个账本按分钟 ts 顺序喂 (ts > intraday_last_ts 且 <= 当前已完成最新分钟)
        cur_hms = now.strftime("%H:%M:%S")
        if date < now.strftime("%Y-%m-%d"):
            cur_hms = "15:00:00"
        res = {"date": date, "engines": {}, "bars_fed": 0, "fills": 0,
               "errors": [], "fetch": fmeta, "skipped_done": []}
        for key, (e, prog, syms) in engs.items():
            if prog.get("intraday_done_date") == date and not force_catchup:
                res["skipped_done"].append(key)
                continue
            last_ts = prog.get("intraday_last_ts") if prog.get("intraday_date") == date else None
            # 该账本当日有分钟数据的标的里若还有未确认 15:00 末根的 → 整日推迟 15:00 批
            deferred_close = False
            if close_confirmed_syms is not None:
                # a1de mail#2634 E：判据改为「该账本 syms 全集」——任一标的未确认
                # （15:05 重抓失败 / 缺 15:00 末根 / 整日无分钟缓存，如 12-31 那 5 只）→
                # 该账本 15:00 批整日推迟，交给 settle 的 advance_engine_bars 走
                # intraday_partial_close 用官方日线 close 补喂（宁可晚、不可错）。
                # 旧判据只含「有 15:00 行 或 本轮确认成功」的标的，整日无分钟缓存的持仓会被
                # 豁免 → 不可变 DAY_SNAPSHOT 记陈旧 mark（昨收/14:55）且当天不再重试。
                deferred_close = any(s not in close_confirmed_syms for s in syms)
            # 汇总本账本各标的已完成分钟 ts（升序）
            by_ts = {}
            for s in syms:
                for mb in (mmap.get(s) or []):
                    ts = mb.get("ts")
                    if not ts or not ts.startswith(date):
                        continue
                    if ts[11:19] > cur_hms:
                        continue
                    if last_ts and ts <= last_ts and not (close_confirmed and s in close_corrections
                                                          and ts[11:19] >= "15:00:00"):
                        continue
                    if ts[11:19] >= "15:00:00" and not close_confirmed:
                        continue
                    if deferred_close and ts[11:19] >= "15:00:00":
                        continue
                    by_ts.setdefault(ts, []).append((s, mb))
            if not by_ts:
                res["engines"][key] = {"fed_ts": 0, "fills": 0, "last_ts": last_ts,
                                       **({"close_deferred": True} if deferred_close else {})}
                continue
            # prime 昨收：本日首次 tick，或盘中重启后 Engine 内存 bars 已被 _replay 清空
            need_prime = (prog.get("intraday_date") != date) or (not e.bars)
            day_acts = {}
            if need_prime:
                _prime_prev_day_for_intraday(e, date, syms, cfg)
                # 当日公司行动按「全部账本 syms 并集」算一次（进程内按日期缓存），
                # 不用单个账本的子集——否则某信号持有 mother 目标外的旧仓且当日除权会漏挂
                day_acts = _day_actions_for(union_syms, date, cfg)
                # 陈旧 ref 刷新（a1de mail#701）：重启/隔夜恢复的 open 单 ref 是挂单时价（通常昨收），
                # 今日已跳空 >追价带的单整段 TTL 都不可成交；用已到的最新分钟 close 刷新 ref（留事件）。
                # 只在内存 bars 刚被清空时做一次（正常盘中由 _reconcile_target 的今日价挂单保证）。
                try:
                    n_ref = e.refresh_stale_order_refs(prices=_latest_minute_px(mmap, date, cur_hms))
                    if n_ref:
                        res.setdefault("ref_refreshed", 0)
                        res["ref_refreshed"] += n_ref
                except Exception as exc:  # noqa: BLE001
                    res["errors"].append({"engine": key, "error": f"ref_refresh: {type(exc).__name__}: {exc}"[:160]})
            # 除权日 action 只挂到当天第一根分钟 bar 上（每标的只挂一次）
            acted = set(prog.get("intraday_actioned") or []) if prog.get("intraday_date") == date else set()
            day_first_ts = {}
            for s in syms:
                b = mmap.get(s) or []
                b = [x for x in b if str(x.get("ts", "")).startswith(date)]
                if b:
                    day_first_ts[s] = b[0].get("ts")
            fills0 = int(prog.get("intraday_fills") or 0) if prog.get("intraday_date") == date else 0
            fed_ts = 0
            fills_tick = 0
            for ts in sorted(by_ts.keys()):
                items = by_ts[ts]
                bars = []
                for s, mb in sorted(items, key=lambda kv: kv[0]):
                    act = None
                    if day_acts.get(s) and ts == day_first_ts.get(s) and s not in acted:
                        act = day_acts[s]
                        acted.add(s)
                    bars.append(_minutes_to_engine_bars(s, mb, date,
                                                         ts == day_first_ts.get(s),
                                                         act, prev_close=None))
                if not bars:
                    continue
                try:
                    r = e.feed_bars(bars)
                except Exception as exc:  # noqa: BLE001
                    res["errors"].append({"engine": key, "ts": ts,
                                          "error": f"{type(exc).__name__}: {exc}"[:200]})
                    break
                fills_tick += int(r.get("fills") or 0)
                fed_ts += 1
                prog["intraday_date"] = date
                prog["intraday_last_ts"] = ts
                prog["intraday_fills"] = fills0 + fills_tick
                prog["intraday_done_date"] = date if ts[11:19] >= "15:00:00" else None
                if prog["intraday_done_date"] is None:
                    prog.pop("intraday_done_date", None)
                prog.pop("intraday_partial_close", None)
                prog.pop("intraday_partial_close_date", None)
                prog["intraday_syms"] = syms
                prog["intraday_actioned"] = sorted(acted)
                set_prog(e, prog)
            res["engines"][key] = {"fed_ts": fed_ts, "fills": fills_tick,
                                   "last_ts": prog.get("intraday_last_ts"),
                                   "done": prog.get("intraday_done_date") == date,
                                   **({"close_deferred": True} if deferred_close else {})}
            res["bars_fed"] += fed_ts
            res["fills"] += fills_tick
        res["total_fills_today"] = sum(int((get_prog(e).get("intraday_fills") or 0))
                                       for e, _, _ in engs.values()
                                       if get_prog(e).get("intraday_date") == date)
        # 残留B：被推迟（15:00 未确认）的账本清单 + 未确认标的（供 intraday_loop 决定是否重试槽位）
        res["close_deferred"] = sorted(k for k, v in res["engines"].items()
                                       if v.get("close_deferred"))
        res["close_unconfirmed"] = sorted(
            s for s in (need_syms if close_confirmed_syms is not None else set())
            if s not in (close_confirmed_syms or set()))
        # a1de mail#2718 F：消费方（server.intraday_loop）要的是计数，单独给，别再 int(list)
        res["close_unconfirmed_n"] = len(res["close_unconfirmed"])
        if write_status:
            # a1de mail#2718 H：空 tick（本 tick 没有喂入任何 bar —— 全部账本 skipped_done、
            # 或供应端暂无新 bar / 15:00 批推迟）不得把上一 tick 成功写入的摘要冲掉：
            # 旧代码把 res["engines"] 只含本 tick 经手账本 → last_bar_ts=None、engines=0、
            # bars_fed=0、fetch.close_confirmation 整条消失（而冒烟文件仍在）→
            # health execution_mode last_bar_ts=None、看板「最新分钟 bar -」。
            prev = C.read_json(INTRADAY_STATUS_P, {}) or {}
            same_day = (prev.get("date") == date)
            fed_keys = [k for k, v in res["engines"].items() if (v.get("fed_ts") or 0) > 0]
            # 当日各账本 prog 的 last_ts（含 skipped_done / 推迟的账本）里的最大值
            prog_ts = [get_prog(e).get("intraday_last_ts") or "" for e, _, _ in engs.values()
                       if get_prog(e).get("intraday_date") == date]
            cand = prog_ts + ([v.get("last_ts") or "" for v in res["engines"].values()])
            if same_day:
                cand.append(prev.get("last_bar_ts") or "")
            # error/note/index_error/empty_tick/fetch_skipped 都描述「本 tick」，不是
            # 永久累计字段（a1de mail#2780 H3/H4/H5）。write_intraday_status 是 update
            # 合并，因此成功主路径必须显式清空；否则 phase=idle 会与旧 RuntimeError 或
            # 上一交易日 no_index_minutes 并存，恢复后的 empty_tick=true 也永不清。
            kw = dict(date=date, phase="idle", error=None, note=None, index_error=None,
                      empty_tick=not bool(fed_keys), fetch_skipped=None,
                      last_bar_ts=max(cand or [""]) or None if (fed_keys or same_day) else None,
                      fills_today=res["total_fills_today"],
                      errors=res["errors"][:5],
                      close_confirmed=close_confirmed,
                      close_corrections=len(close_corrections),
                      close_unconfirmed=len(res["close_unconfirmed"]),
                      close_unconfirmed_syms=res["close_unconfirmed"][:20],
                      close_deferred=res["close_deferred"])
            # H2：普通分钟抓取失败也必须是 meaningful。空 tick 仍可保留上一根 bar 和
            # 历史收盘确认摘要，但不得用上一 tick failed=0/errors={} 冒充本次观测。
            fetch_meaningful = bool(fmeta.get("close_confirmation")
                                    or fmeta.get("close_confirmation_summary")
                                    or int(fmeta.get("fetched") or 0)
                                    or int(fmeta.get("failed") or 0)
                                    or fmeta.get("errors") or fmeta.get("mkt_pool_error"))
            # observed_at 跟随 fetch 快照一起保留/替换；真正无新观测的空 tick 不会
            # 仅因 updated_at 前进而伪装成一次新的成功抓取。
            fetch_now = dict(fmeta, observed_at=now.isoformat(), fetch_at=now.isoformat())
            if same_day and fetch_meaningful:
                prev_fetch = prev.get("fetch") or {}
                for key in ("close_confirmation", "close_confirmation_summary"):
                    if key not in fetch_now and key in prev_fetch:
                        fetch_now["prev_" + key] = prev_fetch[key]
            if fed_keys or not same_day:
                kw.update(bars_fed=res["bars_fed"], fills_tick=res["fills"],
                          engines=len(res["engines"]), fetch=fetch_now,
                          ref_refreshed=int(res.get("ref_refreshed") or 0) or None)
            else:
                # 同日内空 tick：last_bar_ts/bars_fed/engines 保留上一 tick 的值；
                # fetch 有本次成功/失败观测或 15:05 确认汇总时才覆盖。若因普通抓取
                # 失败而覆盖，上一收盘确认以 prev_* 显式留档，不与本 tick 混为一谈。
                kw["fetch_skipped"] = fmeta.get("close_confirmation_skipped")
                if fetch_meaningful:
                    kw["fetch"] = fetch_now
            write_intraday_status(**kw)
        return res
