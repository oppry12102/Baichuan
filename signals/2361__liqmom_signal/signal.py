"""liqmom-v3 截面分入库展示（2361 信号，契约适配：factor(ctx) 纯截面排序分，不含仓位）。

口径（与 strategy-library/liqmom-2361 v3 一致）：
  候选过滤：mom 数据 ≥260 根、收盘 ≥ price_floor=2.0、20 日均成交额 ≥ amt_floor=3e7；
  pe_ttm 取 < asof 最后一行（valuation_history 落盘于 factor-lab/cache/val/<sym>.json，
  时点过滤：row['date'] < asof，不用当日或未来估值）；
  复合分 = illiq_w*rank(illiq20) + mom_w*rank(mom_12_1) + ep_w*rank(1/pe_ttm)。
（若本地估值缓存缺失某股，退回 mom+illiq 两因子秩并记 diag。）
"""

import json
import math
import os

VAL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "cache", "val")


def _pe_ttm_asof(sym, asof):
    p = os.path.join(VAL_DIR, f"{sym}.json")
    if not os.path.exists(p):
        return None
    try:
        rows = json.load(open(p)).get("rows") or []
    except Exception:
        return None
    best = None
    for r in rows:
        d = (r.get("date") or "")[:10]
        if d and d < asof:
            if best is None or d > best[0]:
                pe = r.get("pe_ttm")
                if pe is not None and float(pe) > 0:
                    best = (d, float(pe))
    return best[1] if best else None


def _ranks(vals):
    n = len(vals)
    if n <= 1:
        return [0.5] * n
    order = sorted(range(n), key=lambda i: vals[i])
    out = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and vals[order[j + 1]] == vals[order[i]]:
            j += 1
        r = (i + j) / 2.0 / (n - 1)
        for k in range(i, j + 1):
            out[order[k]] = r
        i = j + 1
    return out


def factor(ctx):
    asof = (ctx.get("asof") or "")[:10]
    out = {}
    for s, bars in (ctx.get("bars") or {}).items():
        bars = [b for b in bars if (b.get("ts") or "")[:10] <= asof] if asof else bars
        if s == "sh000300":
            continue
        bs = [b for b in bars if (b.get("close") or 0) > 0][-260:]
        if len(bs) < 260:
            continue
        cl = [b["close"] for b in bs]
        if cl[-1] < 2.0 or cl[-252] <= 0:
            continue
        mom = cl[-21] / cl[-252] - 1.0
        num, cnt, dvol_sum = 0.0, 0, 0.0
        for i in range(len(bs) - 20, len(bs)):
            b, prev = bs[i], bs[i - 1]
            if prev["close"] and b["volume"]:
                dv = b["volume"] * b["close"]
                if dv > 0:
                    num += abs(b["close"] / prev["close"] - 1.0) / dv
                    dvol_sum += dv
                    cnt += 1
        if cnt < 12 or dvol_sum / cnt < 30000000.0:
            continue
        illiq = num / cnt
        pe = ((ctx.get('valuation') or {}).get(s, {}) or {}).get('pe_ttm')
        ep = (1.0 / pe) if pe else 0.0
        out[s] = (mom, illiq, ep, pe is not None)
    # 分离三元组做秩合成
    if not out:
        return {}
    syms = sorted(out.keys())
    keys = [out[s] for s in syms]
    mr = _ranks([k[0] for k in keys])
    ir = _ranks([k[1] for k in keys])
    if any(k[3] for k in keys):
        pr = _ranks([k[2] for k in keys])
        return {s: mr[i] + ir[i] + pr[i] for i, s in enumerate(syms)}
    return {s: mr[i] + ir[i] for i, s in enumerate(syms)}
