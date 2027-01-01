#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stock-live 公共基础：路径、配置热读、原子写、北京时间、原版撮合引擎加载。

同时兼容宿主机（/home/oppry/work/xusi/share/stock-live）与容器内（/data/share/stock-live）。
"""
import copy
import hashlib
import json
import os
import sys
from datetime import datetime, timedelta, timezone

BJ = timezone(timedelta(hours=8))


def detect_base():
    env = os.environ.get("STOCK_LIVE_HOME")
    if env and os.path.isdir(env):
        return os.path.abspath(env)
    here = os.path.dirname(os.path.abspath(__file__))          # <BASE>/src
    if os.path.basename(here) == "src" and os.path.isdir(os.path.dirname(here)):
        cand = os.path.dirname(here)
        if os.path.exists(os.path.join(cand, "config.json")) or os.path.isdir(os.path.join(cand, "engine")):
            return cand
    for c in ("/data/share/stock-live", "/home/oppry/work/xusi/share/stock-live"):
        if os.path.isdir(c):
            return c
    return here


BASE = detect_base()
for sub in ("signals", "cache/bars", "cache/actions", "cache/val", "cache/forecast", "cache/fund",
            "state", "state/ledgers", "state/ctx", "reports", "web", "ops", "data_plane"):
    os.makedirs(os.path.join(BASE, sub), exist_ok=True)
os.environ["STOCK_LIVE_HOME"] = BASE

DEFAULTS = {
    "universe": {"lookback_bars": 320, "index_symbol": "sh000300", "extra_universe_symbols": []},
    "signal": {"default_top_n": 20, "min_top_n": 3, "max_top_n": 80, "target_exposure": 0.92,
               "max_single_target": 0.095, "timeout_s": 12, "mem_mb": 1536},
    "fixed_share": {"alpha": 0.15, "eta": 1.2, "smooth": 5, "z_window": 20, "max_single": 0.15,
                    "ret_scale_floor": 0.004, "cold_start_scale": "cs_sd"},
    "engine_common": {
        "max_single_weight": 0.10, "sector_cap": 1.0, "cash_floor": 0.05,
        "daily_loss_breaker": 0.5, "total_drawdown_breaker": 0.8, "total_drawdown_release": 0.78,
        "total_drawdown_freeze_days": 5, "stop_loss_pct": 0.0, "max_order_notional_pct": 0.0,
        "bar_stale_freeze_seconds": 86400, "rebalance_tol_lots": 1, "rebalance_tol_pct": 0.005,
    },
    "mother": {"cash_initial": 50000000.0, "rebalance_mode": "daily_target"},
    "signal_account": {"cash_initial": 5000000.0},
    "data": {"arena_data_url": "http://127.0.0.1:9560",
             "d093_url": "http://43.163.222.19:8600/api/v1/kline",
             "mkt_url": "http://49.232.26.253:8604/kline/daily",
             "history_start": "2017-01-01", "fetch_workers": 24, "fetch_timeout_s": 6,
             "parallel_history_refresh": True, "readiness": {"coverage_min": 0.98, "sina_reference_min": 0.90,
                           "price_rel_tolerance": 0.005, "price_abs_floor": 0.02,
                           "volume_rel_tolerance": 0.10, "divergence_ratio_max": 0.02,
                           "retry_seconds": 300}},
    "schedule": {"poll_seconds": 45, "eod_ready_hms": "15:30:00", "peer_report": True,
                 "peer_report_max_chars": 6500},
    "web": {"bind": "0.0.0.0", "port": 8625},
    "control": {"bind": "127.0.0.1", "port": 9535},
    "execution": {"mode": "daily_replay", "bar_minutes": 5, "poll_seconds": 20,
                  "fetch_workers": 4, "fetch_timeout_s": 10, "fetch_retries": 2,
                  "source": "sina", "mkt_minute_fallback": True,
                  "close_confirm_hms": "15:05:00"},
}


def _deep_merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config():
    p = os.path.join(BASE, "config.json")
    raw = {}
    try:
        with open(p, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        raw = {}
    return _deep_merge(DEFAULTS, raw)


def now_bj():
    return datetime.now(BJ)


def today_bj():
    return now_bj().strftime("%Y-%m-%d")


def atomic_write_json(path, obj, indent=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + f".tmp.{os.getpid()}.{id(obj):x}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=indent)
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def sha256_file(path):
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return ""


def load_tokens():
    return read_json(os.path.join(BASE, "config_tokens.json"), {}) or {}


_ENGINE_CLS = None
_CA_MOD = None


def get_engine_cls():
    global _ENGINE_CLS
    if _ENGINE_CLS is None:
        ed = os.path.join(BASE, "engine")
        if ed not in sys.path:
            sys.path.insert(0, ed)
        from arena_engine import Engine  # noqa: E402
        _ENGINE_CLS = Engine
    return _ENGINE_CLS


def get_parse_cn_ts():
    ed = os.path.join(BASE, "engine")
    if ed not in sys.path:
        sys.path.insert(0, ed)
    from arena_engine import parse_cn_ts  # noqa: E402
    return parse_cn_ts


def get_ca():
    """公司行动模块（arena_actions）。

    a1de mail#3226：CACHE_DIR 过去只在首次 import 时设一次并随 `_CA_MOD` 粘住——
    任何隔离探针/单测在首次调用后把 `C.BASE` 切到 tempdir，`ca.CACHE_DIR` 仍指生产，
    散表 `cache/actions/*.json` 就穿过 tempdir 落到生产。改为**每次调用都按当前
    BASE 重锚**（一行、幂等、成本可忽略），使「切 BASE 的隔离调用绝不写生产」成为硬不变量。
    """
    global _CA_MOD
    if _CA_MOD is None:
        cfg = load_config()
        os.environ["ARENA_DATA_URL"] = cfg["data"]["arena_data_url"]
        srcd = os.path.join(BASE, "src")
        if srcd not in sys.path:
            sys.path.insert(0, srcd)
        import arena_actions as ca  # noqa: E402
        _CA_MOD = ca
    # a1de mail#3340：三处路径常量一起按当前 BASE 重锚（actions 散表 / 腾讯前复权快照层 /
    # 对账修正表）——任一处留在 HERE(=src/) 都会让「切 BASE 的隔离调用」写穿或读穿生产。
    _CA_MOD.anchor_base(BASE)
    os.makedirs(_CA_MOD.CACHE_DIR, exist_ok=True)
    return _CA_MOD


def engine_config_for(kind, cfg=None):
    cfg = cfg or load_config()
    out = dict(cfg["engine_common"])
    if kind == "mother":
        out["cash_initial"] = float(cfg["mother"]["cash_initial"])
    else:
        out["cash_initial"] = float(cfg["signal_account"]["cash_initial"])
    return out
