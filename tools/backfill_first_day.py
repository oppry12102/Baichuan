#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次性回填 flog.first_day（e62e mail#5453 follow-up，2027-01-02）。

对象：cache/bars 里 min(local) > floor（晚上市标的：上市首日晚于指数首个交易日），且
state/bars_fetch_log.json 的该只条目没有 first_day 的标的。
判据（与 src/market.py::_confirmed_first_day 同）：用 20 天小窗口抓
[history_start, local_min + 20 天]，两源（mkt ∪ d093）并集最早日 == 本地最早日，
且无「可疑失败」（非 404 的抓取错误）→ 认定该日就是「自 floor 起两源可达最早日」（window-bound，a1de #5752 B），
写进 flog.first_day + first_day_floor（floor 变了自动失效）。
- 只写 state/bars_fetch_log.json（全局锁内重读—改—写）；不写 cache/bars / journal / sources_health。
- 默认 dry-run；--apply 才落盘。
- 也可 `--from-evidence <json>` 离线回填（用先前核验结果，不再联网）。

用法：python3 tools/backfill_first_day.py [--apply] [--from-evidence <path>]
"""
import datetime as _dt
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BASE = str(Path(__file__).resolve().parents[1])
sys.path.insert(0, BASE + "/src")
import common as C  # noqa: E402
import market as M  # noqa: E402

APPLY = "--apply" in sys.argv
EVID = None
if "--from-evidence" in sys.argv:
    EVID = sys.argv[sys.argv.index("--from-evidence") + 1]


def _probe(sym, local_min, cfg, hs):
    end = (_dt.date.fromisoformat(local_min) + _dt.timedelta(days=20)).isoformat()
    bars, summary, raw = M.fetch_remote_pair(sym, hs, end, cfg, timeout=10)
    rdays = set(raw.get("mkt") or {}) | set(raw.get("d093") or {})
    return {"sym": sym, "local_min": local_min,
            "d093_min": min(raw.get("d093") or {}) if raw.get("d093") else None,
            "mkt_min": min(raw.get("mkt") or {}) if raw.get("mkt") else None,
            "errors": summary.get("errors") or {},
            "rdays_min": min(rdays) if rdays else None}


def main():
    cfg = C.load_config()
    hs = cfg["data"]["history_start"]
    idx = cfg["universe"]["index_symbol"]
    floor = str(M._history_floor(hs, cfg))     # 与 src/market.py 同一口径（= need_start 起本地指数首个交易日）
    flog = json.load(open(os.path.join(BASE, "state", "bars_fetch_log.json"), encoding="utf-8"))
    syms = sorted(f[:-5] for f in os.listdir(os.path.join(BASE, "cache", "bars")) if f.endswith(".json"))
    todo = []
    for s in syms:
        b = M.load_local_bars(s, use_mem=False)
        if not b:
            continue
        mn = min(b)
        if mn <= floor:
            continue
        if (flog.get(s) or {}).get("first_day"):
            continue
        todo.append((s, mn))
    print(json.dumps({"floor": floor, "history_start": hs, "n_todo": len(todo)}, ensure_ascii=False))
    if EVID:
        ev = {r["sym"]: r for r in json.load(open(EVID, encoding="utf-8"))}
        res = [ev[s] for s, _ in todo if s in ev]
    else:
        with ThreadPoolExecutor(max_workers=16) as ex:
            res = list(ex.map(lambda a: _probe(a[0], a[1], cfg, hs), todo))
    confirmed, rejected = {}, []
    for r in res:
        s, mn = r["sym"], r["local_min"]
        suspicious = {k: v for k, v in (r.get("errors") or {}).items()
                      if v and "404" not in str(v)}
        rmin = r.get("rdays_min")
        if rmin is None:
            rmin = min([x for x in (r.get("d093_min"), r.get("mkt_min")) if x], default=None)
        if suspicious or rmin != mn:
            rejected.append({"sym": s, "local_min": mn, "rmin": rmin, "errors": r.get("errors")})
            continue
        confirmed[s] = mn
    out = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "floor": floor, "n_confirmed": len(confirmed), "n_rejected": len(rejected),
           "rejected": rejected[:40], "apply": APPLY}
    if APPLY and confirmed:
        with M._bars_file_lock():
            disk = M._fetch_log()
            n = 0
            for s, fd in confirmed.items():
                ent = disk.get(s)
                if ent is None:
                    continue
                if ent.get("first_day"):
                    continue
                ent["first_day"] = fd
                ent["first_day_floor"] = floor          # 与 src/market.py 同：floor 变了自动失效（a1de #5752 B）
                n += 1
            M._save_fetch_log(disk)
        out["written"] = n
    print(json.dumps(out, ensure_ascii=False, indent=1)[:3000])


if __name__ == "__main__":
    main()
